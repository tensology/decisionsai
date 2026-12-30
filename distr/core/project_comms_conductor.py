"""Attention-aware Project Communication Conductor for DecisionsAI.

Sits above workflow step/run notifications and below HumanEngagementService.
Silences routine internal step transitions (step starts, model routing,
passing intermediate steps, internal review/correction bounces) and coalesces
completed tickets into one plain-English project brief at natural wave
boundaries, while allowing genuine human decision gates and unrecoverable
failures to interrupt immediately.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Literal, Optional

logger = logging.getLogger(__name__)

EventTier = Literal["silent_log", "batched_digest", "immediate_interrupt"]
CommsMode = Literal["wave_digest", "decisions_only", "verbose"]

DEFAULT_COMMS_MODE: CommsMode = "wave_digest"
DEFAULT_COALESCE_SECONDS: int = 180
VALID_COMMS_MODES: tuple[str, ...] = ("wave_digest", "decisions_only", "verbose")

_JARGON_STRIP_RES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\b(?:workflow\s+)?run\s*#?\d+\b"), ""),
    (re.compile(r"(?i)\bstep\s+\d+(?:\s+of\s+\d+)?\b"), ""),
    (re.compile(r"(?i)\b(?:run|ticket|step|workflow)\s+id\s*[:#]?\s*\d+\b"), ""),
    (re.compile(r"(?i)\b(?:deepseek|gemini|qwen|claude|gpt|openrouter|ollama|codex|pi)[a-z0-9/._:-]*\b"), ""),
    (re.compile(r"(?<!\w)(?:~?/|[A-Za-z]:\\)[^\s,;]+"), ""),
    (re.compile(r"[`*_#]+"), ""),
)


@dataclass(frozen=True)
class ConductorAction:
    """Result of recording a workflow outcome with the conductor."""

    action: Literal["deliver_now", "queued_for_wave", "silent"]
    brief_text: str = ""
    item_count: int = 0
    item_ids: tuple[int, ...] = ()
    mode: CommsMode = DEFAULT_COMMS_MODE


def classify_workflow_event(
    *,
    event_kind: str,
    requires_response: bool = False,
    status: str = "",
    mode: str = DEFAULT_COMMS_MODE,
) -> EventTier:
    """Map a workflow event to silent_log, batched_digest, or immediate_interrupt."""
    norm_kind = (event_kind or "").strip().lower()
    norm_status = (status or "").strip().lower()
    norm_mode = (mode or DEFAULT_COMMS_MODE).strip().lower()
    if norm_mode not in VALID_COMMS_MODES:
        norm_mode = DEFAULT_COMMS_MODE

    if requires_response or norm_status == "failed" or norm_kind in {"run_failed", "decision_required"}:
        return "immediate_interrupt"
    if norm_mode == "verbose" and norm_kind in {"run_start", "run_done", "step_done"}:
        return "immediate_interrupt"
    if norm_kind == "run_done":
        if norm_mode == "decisions_only":
            return "silent_log"
        return "batched_digest"
    # step_start, route_selection, step_done, failover, internal 2194<->2195 bounce
    return "silent_log"


def strip_workflow_jargon(text: str, *, max_chars: int = 240) -> str:
    """Remove step/run IDs, file paths, model names, and markdown from user-facing prose."""
    clean = str(text or "")
    for pattern, repl in _JARGON_STRIP_RES:
        clean = pattern.sub(repl, clean)
    clean = re.sub(r"\s+([,.!?])", r"\1", clean)
    clean = re.sub(r"\s+", " ", clean).strip(" ,;:-")
    if len(clean) > max_chars:
        clean = clean[: max_chars - 1].rsplit(" ", 1)[0].rstrip(" ,;:-") + "..."
    return clean


def _short_ticket_name(title: str) -> str:
    """Trim Plan/Phase prefixes into a crisp human-readable item name."""
    raw = strip_workflow_jargon(title, max_chars=90)
    # Strip leading "Plan 30 · Phase 8 - " or "Plan 30 Phase 8:" boilerplate
    raw = re.sub(r"(?i)^plan\s+\d+\s*[·\-:]?\s*phase\s+\d+\s*[·\-—–:]\s*", "", raw).strip()
    raw = re.sub(r"\s+", " ", raw).strip(" .:-")
    return raw or "a ticket"


def compose_project_brief(
    project_name: str,
    items: list[dict[str, Any]],
    *,
    waiting_count: int = 0,
) -> str:
    """Compose a 1-to-3 sentence plain-English project brief with zero internal jargon."""
    if not items:
        return ""
    proj = strip_workflow_jargon(project_name, max_chars=60) or "Project"
    completed = [i for i in items if str(i.get("outcome") or "").lower() == "completed"]
    failed = [i for i in items if str(i.get("outcome") or "").lower() == "failed"]
    cancelled = [i for i in items if str(i.get("outcome") or "").lower() == "cancelled"]

    parts: list[str] = []
    if len(completed) == 1 and not failed and not cancelled:
        name = _short_ticket_name(str(completed[0].get("ticket_title") or ""))
        parts.append(f"{proj} update: {name} finished and passed checks.")
    elif completed:
        names = [_short_ticket_name(str(i.get("ticket_title") or "")) for i in completed[:3]]
        listed = ", ".join(names)
        extra = f" and {len(completed) - 3} more" if len(completed) > 3 else ""
        parts.append(f"{proj} update: {len(completed)} items finished and moved to QA ({listed}{extra}).")

    if failed:
        fail_names = ", ".join(_short_ticket_name(str(i.get("ticket_title") or "")) for i in failed[:2])
        parts.append(f"{len(failed)} item{'s' if len(failed) != 1 else ''} hit a blocker ({fail_names}).")

    if cancelled and not completed and not failed:
        parts.append(f"{proj} update: {len(cancelled)} item{'s were' if len(cancelled) != 1 else ' was'} stopped.")

    if waiting_count > 0:
        parts.append(f"{waiting_count} decision{'s' if waiting_count != 1 else ''} waiting on you.")
    elif not failed:
        parts.append("Nothing needed from you.")

    return " ".join(parts).strip()


def parse_comms_preference_command(text: str) -> Optional[dict[str, str]]:
    """Detect natural-language verbosity/summary requests from Paul."""
    low = re.sub(r"\s+", " ", (text or "").strip().lower())
    if not low:
        return None
    if any(p in low for p in (
        "only tell me when you need me",
        "decisions only",
        "stop narrating",
        "too much detail",
        "be quiet unless",
        "silent mode",
    )):
        return {"action": "set_mode", "mode": "decisions_only"}
    if any(p in low for p in ("wave summaries", "wave digest", "summary at the end", "batch summaries")):
        return {"action": "set_mode", "mode": "wave_digest"}
    if any(p in low for p in ("verbose updates", "tell me every step", "narrate everything")):
        return {"action": "set_mode", "mode": "verbose"}
    if any(p in low for p in ("give me a summary", "project summary", "status summary", "what finished")):
        return {"action": "flush_summary"}
    return None


def _get_engine(engine=None):
    if engine is not None:
        return engine
    from distr.core.db import engine as default_engine

    return default_engine


def _ensure_tables(engine=None) -> None:
    from sqlalchemy import text

    eng = _get_engine(engine)
    with eng.connect() as conn:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS project_comms_digest_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id INTEGER NOT NULL DEFAULT 0,
                board_id INTEGER,
                run_id INTEGER,
                ticket_id INTEGER,
                ticket_title TEXT NOT NULL DEFAULT '',
                outcome TEXT NOT NULL DEFAULT 'completed',
                summary_line TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                delivered_at REAL
            )
        """))
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS project_comms_preferences (
                project_id INTEGER PRIMARY KEY,
                mode TEXT NOT NULL DEFAULT 'wave_digest',
                coalesce_seconds INTEGER NOT NULL DEFAULT 180,
                updated_at REAL NOT NULL
            )
        """))
        conn.commit()


def get_project_comms_mode(project_id: Optional[int] = None, *, engine=None) -> tuple[CommsMode, int]:
    """Return (mode, coalesce_seconds) for a project, falling back to global (project_id=0)."""
    from sqlalchemy import text

    try:
        _ensure_tables(engine)
        eng = _get_engine(engine)
        pid = int(project_id or 0)
        with eng.connect() as conn:
            row = conn.execute(
                text("SELECT mode, coalesce_seconds FROM project_comms_preferences WHERE project_id=:pid"),
                {"pid": pid},
            ).fetchone()
            if not row and pid != 0:
                row = conn.execute(
                    text("SELECT mode, coalesce_seconds FROM project_comms_preferences WHERE project_id=0"),
                ).fetchone()
        if row:
            mode = str(row[0] or DEFAULT_COMMS_MODE).strip().lower()
            if mode not in VALID_COMMS_MODES:
                mode = DEFAULT_COMMS_MODE
            coalesce = max(15, int(row[1] or DEFAULT_COALESCE_SECONDS))
            return mode, coalesce  # type: ignore[return-value]
    except Exception:
        logger.debug("Could not read project comms preferences", exc_info=True)
    return DEFAULT_COMMS_MODE, DEFAULT_COALESCE_SECONDS


def set_project_comms_mode(
    project_id: Optional[int],
    mode: str,
    *,
    coalesce_seconds: int = DEFAULT_COALESCE_SECONDS,
    engine=None,
) -> CommsMode:
    """Persist per-project (or global project_id=0) communication mode."""
    from sqlalchemy import text

    norm_mode = (mode or DEFAULT_COMMS_MODE).strip().lower()
    if norm_mode not in VALID_COMMS_MODES:
        raise ValueError(f"Unsupported comms mode: {mode}")
    _ensure_tables(engine)
    eng = _get_engine(engine)
    pid = int(project_id or 0)
    with eng.connect() as conn:
        conn.execute(
            text("""
                INSERT INTO project_comms_preferences(project_id, mode, coalesce_seconds, updated_at)
                VALUES (:pid, :mode, :coalesce, :now)
                ON CONFLICT(project_id) DO UPDATE SET
                    mode=excluded.mode,
                    coalesce_seconds=excluded.coalesce_seconds,
                    updated_at=excluded.updated_at
            """),
            {"pid": pid, "mode": norm_mode, "coalesce": max(15, int(coalesce_seconds)), "now": time.time()},
        )
        conn.commit()
    return norm_mode  # type: ignore[return-value]


def _count_other_active_runs(project_id: int, exclude_run_id: Optional[int], *, engine=None) -> int:
    """Count other in-flight workflow runs belonging to the same project/board."""
    from sqlalchemy import text

    if not project_id:
        return 0
    try:
        eng = _get_engine(engine)
        with eng.connect() as conn:
            # Check if auto_workflow_runs exists in this DB
            tbl = conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='table' AND name='auto_workflow_runs'")
            ).fetchone()
            if not tbl:
                return 0
            rows = conn.execute(
                text(
                    "SELECT id, run_data FROM auto_workflow_runs "
                    "WHERE status IN ('running', 'starting')"
                )
            ).fetchall()
        active = 0
        for row in rows:
            rid = int(row[0] or 0)
            if exclude_run_id is not None and rid == int(exclude_run_id):
                continue
            raw = str(row[1] or "")
            # Match project_id in JSON run_data cleanly without crashing on malformed rows
            if f'"project_id": {project_id}' in raw or f'"project_id":{project_id}' in raw:
                active += 1
        return active
    except Exception:
        logger.debug("Could not count active runs for project %s", project_id, exc_info=True)
        return 0


def record_project_outcome(
    *,
    project_id: Optional[int],
    board_id: Optional[int] = None,
    run_id: Optional[int] = None,
    ticket_id: Optional[int] = None,
    ticket_title: str = "",
    project_name: str = "",
    outcome: str = "completed",
    summary_line: str = "",
    active_runs_override: Optional[int] = None,
    now: Optional[float] = None,
    engine=None,
) -> ConductorAction:
    """Record a terminal run outcome and decide whether to queue or flush a project brief."""
    from sqlalchemy import text

    pid = int(project_id or 0)
    norm_outcome = (outcome or "completed").strip().lower()
    mode, coalesce_s = get_project_comms_mode(pid, engine=engine)
    tier = classify_workflow_event(event_kind="run_done", status=norm_outcome, mode=mode)

    ts = float(now if now is not None else time.time())
    _ensure_tables(engine)
    eng = _get_engine(engine)

    with eng.connect() as conn:
        conn.execute(
            text("""
                INSERT INTO project_comms_digest_queue(
                    project_id, board_id, run_id, ticket_id, ticket_title,
                    outcome, summary_line, created_at, delivered_at
                )
                VALUES (:pid, :bid, :rid, :tid, :title, :outcome, :summary, :now, NULL)
            """),
            {
                "pid": pid,
                "bid": board_id,
                "rid": run_id,
                "tid": ticket_id,
                "title": ticket_title or "",
                "outcome": norm_outcome,
                "summary": summary_line or "",
                "now": ts,
            },
        )
        conn.commit()

    if tier == "silent_log":
        return ConductorAction(action="silent", mode=mode)

    if tier == "immediate_interrupt":
        flushed = flush_project_digest(pid, project_name=project_name, force=True, now=ts, engine=engine)
        return ConductorAction(
            action="deliver_now",
            brief_text=flushed.brief_text,
            item_count=flushed.item_count,
            item_ids=flushed.item_ids,
            mode=mode,
        )

    other_active = (
        int(active_runs_override)
        if active_runs_override is not None
        else _count_other_active_runs(pid, exclude_run_id=run_id, engine=engine)
    )
    if other_active == 0:
        flushed = flush_project_digest(pid, project_name=project_name, force=True, now=ts, engine=engine)
        return ConductorAction(
            action="deliver_now",
            brief_text=flushed.brief_text,
            item_count=flushed.item_count,
            item_ids=flushed.item_ids,
            mode=mode,
        )

    # Check whether the oldest undelivered item has exceeded the coalesce window
    with eng.connect() as conn:
        oldest = conn.execute(
            text(
                "SELECT MIN(created_at) FROM project_comms_digest_queue "
                "WHERE project_id=:pid AND delivered_at IS NULL"
            ),
            {"pid": pid},
        ).fetchone()
    if oldest and oldest[0] is not None and (ts - float(oldest[0])) >= coalesce_s:
        flushed = flush_project_digest(pid, project_name=project_name, force=True, now=ts, engine=engine)
        return ConductorAction(
            action="deliver_now",
            brief_text=flushed.brief_text,
            item_count=flushed.item_count,
            item_ids=flushed.item_ids,
            mode=mode,
        )

    return ConductorAction(action="queued_for_wave", mode=mode)


def flush_project_digest(
    project_id: Optional[int],
    *,
    project_name: str = "",
    waiting_count: int = 0,
    force: bool = False,
    now: Optional[float] = None,
    engine=None,
) -> ConductorAction:
    """Compose and mark delivered all pending digest items for a project."""
    from sqlalchemy import text

    pid = int(project_id or 0)
    mode, _ = get_project_comms_mode(pid, engine=engine)
    if not force and mode == "decisions_only":
        return ConductorAction(action="silent", mode=mode)

    ts = float(now if now is not None else time.time())
    _ensure_tables(engine)
    eng = _get_engine(engine)

    with eng.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT id, ticket_id, ticket_title, outcome, summary_line "
                "FROM project_comms_digest_queue "
                "WHERE project_id=:pid AND delivered_at IS NULL "
                "ORDER BY id ASC"
            ),
            {"pid": pid},
        ).fetchall()
        if not rows:
            return ConductorAction(action="silent", mode=mode)
        ids = tuple(int(r[0]) for r in rows)
        items = [
            {
                "id": int(r[0]),
                "ticket_id": r[1],
                "ticket_title": str(r[2] or ""),
                "outcome": str(r[3] or "completed"),
                "summary_line": str(r[4] or ""),
            }
            for r in rows
        ]
        brief = compose_project_brief(project_name or "Project", items, waiting_count=waiting_count)
        placeholders = ",".join(str(i) for i in ids)
        conn.execute(
            text(f"UPDATE project_comms_digest_queue SET delivered_at=:now WHERE id IN ({placeholders})"),
            {"now": ts},
        )
        conn.commit()
    return ConductorAction(
        action="deliver_now",
        brief_text=brief,
        item_count=len(ids),
        item_ids=ids,
        mode=mode,
    )

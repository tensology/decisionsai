"""Thin work operator: intake → run → status → client draft → send/revise.

Chat/voice/Telegram dispatch here. Execution stays on project CLI or workflow.
No new chat-stream runtime.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Iterable

from distr.core.work_status_reconcile import as_epoch as _as_epoch
from distr.core.work_status_reconcile import format_age
from distr.core.work_status_reconcile import is_provably_alive

logger = logging.getLogger(__name__)


def _in_use_board_id() -> int:
    from distr.core.db import get_session
    from distr.core.db.kanban import KanbanBoard

    with get_session() as db:
        board = (
            db.query(KanbanBoard)
            .filter(KanbanBoard.in_use.is_(True), KanbanBoard.archived.is_(False))
            .order_by(KanbanBoard.id.desc())
            .first()
        )
        if not board:
            board = (
                db.query(KanbanBoard)
                .filter(KanbanBoard.archived.is_(False), KanbanBoard.source == "database")
                .order_by(KanbanBoard.id.desc())
                .first()
            )
        return int(board.id) if board else 0


def work_intake(
    *,
    board_id: int | None = None,
    messages: list[dict[str, Any]] | None = None,
    keys: list[str] | None = None,
    notify: bool = True,
) -> dict[str, Any]:
    """Batch Jira/email intake onto the board and Telegram-digest it."""
    from distr.core.kanban.jira_intake import run_jira_morning_intake

    resolved = int(board_id or 0) or _in_use_board_id()
    if not resolved:
        return {
            "success": False,
            "action": "intake",
            "spoken_summary": "No Ticket Board is ready for intake yet.",
        }

    mail_source = None
    if messages is None and keys is None:
        from distr.core.kanban.jira_intake import load_intake_email_messages

        loaded = load_intake_email_messages()
        messages = list(loaded.get("messages") or [])
        mail_source = loaded.get("source")

    result = run_jira_morning_intake(
        board_id=resolved,
        messages=messages or [],
        keys=keys,
        notify=notify,
    )
    created = result.get("created") or []
    reason = str(result.get("reason") or "")
    source_bit = f" via {mail_source}" if mail_source else ""
    if reason == "ok" and created:
        notified = bool(result.get("notified"))
        spoken = (
            f"Staged {len(created)} item(s){source_bit} on your board"
            + (" and sent a Telegram digest." if notified else ".")
            + " Nothing sent to any client yet."
        )
    elif reason == "all_known":
        spoken = "Those issues are already on the board. Nothing new to stage."
    elif reason == "no_keys":
        spoken = "No new Jira notification items to intake."
        if mail_source is None and messages is None and keys is None:
            spoken = "No Mailshot or Gmail Jira notifications found for intake."
    else:
        spoken = f"Intake finished with nothing new ({reason})."
    return {
        "success": reason == "ok",
        "action": "intake",
        "spoken_summary": spoken,
        "board_id": resolved,
        "mail_source": mail_source,
        "result": result,
    }


def work_run(ticket_ids: Iterable[int]) -> dict[str, Any]:
    """Dispatch ticket work to project CLI (preferred) or workflow."""
    from distr.core.kanban.jira_intake import start_execution_for_tickets

    ids = [int(x) for x in ticket_ids if x]
    if not ids:
        return {
            "success": False,
            "action": "run",
            "spoken_summary": "Tell me which ticket number to run.",
        }
    result = start_execution_for_tickets(ids)
    started = result.get("started") or []
    cli = sum(1 for row in started if row.get("dispatched") == "cli")
    wf = sum(1 for row in started if row.get("dispatched") == "workflow")
    none = sum(1 for row in started if row.get("dispatched") == "none")
    held = sum(1 for row in started if row.get("dispatched") == "awaiting_approval")
    bits = []
    if cli:
        bits.append(f"{cli} via project CLI")
    if wf:
        bits.append(f"{wf} via workflow")
    if none:
        bits.append(f"{none} waiting for a linked project or workflow")
    if held:
        bits.append(f"{held} waiting for your approval on Telegram (they would change code)")
    spoken = "Started " + (", ".join(bits) if bits else "nothing") + ". I'll ask on Telegram before any client send."
    return {
        "success": not result.get("error"),
        "action": "run",
        "spoken_summary": spoken,
        "started": started,
        "error": result.get("error"),
    }


_TERMINAL_LANES = frozenset({
    "complete", "completed", "done", "closed", "cancelled", "canceled", "archived",
})
_TERMINAL_RUN = frozenset({"completed", "cancelled", "canceled"})
_FAILED_RUN = frozenset({"failed", "error"})
_RUNNING_RUN = frozenset({"running", "waiting", "queued", "initializing", "paused"})
_QUEUED_LIFECYCLE = frozenset({"ticket_created", "queued", "pending"})
_RUNNING_LIFECYCLE = frozenset({"executing", "running", "waiting"})
_FAILED_LIFECYCLE = frozenset({"execution_failed", "failed"})
_DONE_LIFECYCLE = frozenset({
    "awaiting_reply_review", "comment_draft_ready", "reply_sent",
    "jira_auto_transitioned", "completed", "cancelled", "canceled",
})
_CANCELLED = frozenset({"cancelled", "canceled"})


def _norm(value: Any) -> str:
    return str(value or "").strip().lower().replace("-", "_").replace(" ", "_")


def reconcile_work_status_item(
    lifecycle: dict[str, Any] | None,
    ticket: dict[str, Any] | None,
    latest_run: dict[str, Any] | None = None,
    thread: dict[str, Any] | None = None,
    *,
    now: float | None = None,
    include_failures: bool = False,
    explicit_ticket: bool = False,
) -> dict[str, Any] | None:
    """Reconcile one lifecycle row against the live ticket, run, and thread.

    Returns None when the default in-flight view should hide the item.
    """
    current = float(now if now is not None else time.time())
    life = dict(lifecycle or {})
    ticket_id = int(life.get("ticket_id") or (ticket or {}).get("id") or 0)
    ticket_missing = ticket is None
    lane = _norm((ticket or {}).get("lane") or (ticket or {}).get("lane_name"))
    ticket_status = _norm((ticket or {}).get("workflow_status"))
    from distr.core.workflow.checkpoint_gate import presented_checkpoint_status

    run_status = presented_checkpoint_status(
        (latest_run or {}).get("status"),
        latest_run or {},
    )
    life_status = _norm(life.get("status"))
    thread_archived = bool((thread or {}).get("is_archived") or (ticket or {}).get("thread_archived"))
    board_archived = bool((ticket or {}).get("board_archived"))
    merged = bool((ticket or {}).get("merged_into_ticket_id"))

    cancelled = (
        ticket_status in _CANCELLED
        or run_status in _CANCELLED
        or life_status in _CANCELLED
        or lane in {"cancelled", "canceled"}
    )
    completed = (
        ticket_status == "completed"
        or run_status == "completed"
        or life_status in _DONE_LIFECYCLE
        or lane in _TERMINAL_LANES - {"cancelled", "canceled", "archived"}
    )
    failed = (not cancelled) and (
        ticket_status in _FAILED_RUN
        or run_status in _FAILED_RUN
        or life_status in _FAILED_LIFECYCLE
    )
    running = (not cancelled and not completed) and (
        ticket_status in {"running", "waiting"}
        or run_status in {"running", "waiting", "initializing"}
        or life_status in _RUNNING_LIFECYCLE
    )
    queued = (not cancelled and not completed and not running and not failed) and (
        ticket_status in {"queued", ""}
        or run_status in {"queued", "paused"}
        or life_status in _QUEUED_LIFECYCLE
        or (not life_status and not ticket_status and not run_status)
    )

    if cancelled:
        label = "cancelled"
    elif completed:
        label = "completed"
    elif failed:
        label = "failed"
    elif running:
        label = "running" if ticket_status != "waiting" and run_status != "waiting" else "waiting"
    elif queued:
        label = "queued"
    else:
        label = life_status or ticket_status or run_status or "unknown"

    # created_at and lifecycle bookkeeping timestamps are not a live owner.
    # A November ticket whose row was merely read must not look running.
    proof = {
        "pid": (latest_run or {}).get("pid") or (ticket or {}).get("pid") or life.get("pid"),
        "job_queue_live": bool((latest_run or {}).get("job_queue_live") or life.get("job_queue_live")),
        "active_turn": bool((thread or {}).get("active_turn") or life.get("active_turn")),
        "process_live": bool((latest_run or {}).get("process_live") or life.get("process_live")),
        "heartbeat_at": (latest_run or {}).get("heartbeat_at") or life.get("heartbeat_at"),
        "last_activity_at": (latest_run or {}).get("last_activity_at")
        or (latest_run or {}).get("started_at"),
        "started_at": (latest_run or {}).get("started_at"),
        "updated_at": (latest_run or {}).get("session_updated_at"),
    }
    alive = is_provably_alive(proof, now=current)
    if label in {"running", "waiting"} and not alive:
        label = "interrupted"
    elif label == "queued" and not alive:
        label = "stale"

    hidden_reason = ""
    if ticket_missing:
        hidden_reason = "deleted"
    elif thread_archived or board_archived or merged or lane == "archived":
        hidden_reason = "archived"
    elif cancelled:
        hidden_reason = "cancelled"
    elif completed:
        hidden_reason = "completed"
    elif failed and not include_failures:
        hidden_reason = "failed"
    elif label in {"interrupted", "stale"} and not explicit_ticket:
        hidden_reason = "stale"
    elif label not in {"running", "waiting", "queued"} and not explicit_ticket and not (include_failures and failed):
        hidden_reason = "not_in_flight"

    last_activity = (
        (latest_run or {}).get("completed_at")
        or (latest_run or {}).get("started_at")
        or life.get("updated_at")
        or (ticket or {}).get("modified_date")
        or life.get("created_at")
    )
    created = life.get("created_at") or (ticket or {}).get("created_date") or last_activity
    title = str((ticket or {}).get("title") or life.get("issue_key") or f"#{ticket_id}")
    item = {
        "ticket_id": ticket_id,
        "title": title,
        "issue_key": life.get("issue_key") or "",
        "status": label,
        "lifecycle_status": life.get("status") or "",
        "run_status": (latest_run or {}).get("status") or "",
        "execution_kind": life.get("execution_kind") or "",
        "age": format_age(created, now=current),
        "last_activity": format_age(last_activity, now=current),
        "hidden_reason": hidden_reason,
        "include": explicit_ticket or not hidden_reason,
    }
    if not item["include"]:
        return None
    return item


def _latest_run_for_ticket(db, ticket_id: int, run_id: int | None = None):
    from distr.core.db.workflow import AutoWorkflowRun

    query = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.ticket_id == int(ticket_id))
    if run_id:
        matched = query.filter(AutoWorkflowRun.id == int(run_id)).first()
        if matched is not None:
            return matched
    return query.order_by(AutoWorkflowRun.started_at.desc(), AutoWorkflowRun.id.desc()).first()


def _ticket_snapshot(db, ticket) -> dict[str, Any] | None:
    if ticket is None:
        return None
    lane_name = ""
    board_archived = False
    try:
        lane = getattr(ticket, "lane", None)
        lane_name = str(getattr(lane, "name", "") or "")
        board = getattr(lane, "board", None) if lane is not None else None
        board_archived = bool(getattr(board, "archived", False))
    except Exception:
        lane_name = ""
    thread_archived = False
    chat_id = getattr(ticket, "source_chat_id", None)
    if chat_id:
        try:
            from distr.core.db import Chat

            chat = db.get(Chat, int(chat_id))
            thread_archived = bool(chat and chat.is_archived)
        except Exception:
            thread_archived = False
    if not thread_archived:
        try:
            from distr.core.db.workflow import DevelopmentWorkItem

            work_item = (
                db.query(DevelopmentWorkItem)
                .filter(DevelopmentWorkItem.local_ticket_id == int(ticket.id))
                .first()
            )
            if work_item is not None:
                from distr.core.db import Chat

                chat = db.get(Chat, int(work_item.chat_id))
                thread_archived = bool(chat and chat.is_archived)
        except Exception:
            pass
    return {
        "id": int(ticket.id),
        "title": ticket.title or "",
        "workflow_status": ticket.workflow_status or "",
        "lane": lane_name,
        "board_archived": board_archived,
        "thread_archived": thread_archived,
        "merged_into_ticket_id": ticket.merged_into_ticket_id,
        "created_date": ticket.created_date,
        "modified_date": ticket.modified_date,
    }


def _run_snapshot(run) -> dict[str, Any] | None:
    if run is None:
        return None
    from distr.core.workflow.checkpoint_gate import parse_run_data, presented_checkpoint_status

    run_data = parse_run_data(getattr(run, "run_data", None))
    return {
        "id": int(run.id),
        "status": presented_checkpoint_status(run.status, run_data) or (run.status or ""),
        "started_at": run.started_at,
        "completed_at": run.completed_at,
        "waiting_kind": run_data.get("waiting_kind") or "",
        "last_checkpoint_gate": run_data.get("last_checkpoint_gate") or "",
    }


def work_status(
    ticket_id: int | None = None,
    *,
    include_failures: bool = False,
    text: str = "",
) -> dict[str, Any]:
    """Summarize live work: reconcile lifecycle rows against tickets and latest runs."""
    from sqlalchemy import text as sql_text

    from distr.core.db import get_session
    from distr.core.db.kanban import KanbanTicket
    from distr.core.kanban import jira_work_lifecycle as jlife

    request_text = str(text or "").lower()
    if not include_failures and any(token in request_text for token in ("fail", "failed", "failure", "failures")):
        include_failures = True

    jlife.ensure_tables()
    with jlife.engine.connect() as conn:
        if ticket_id:
            rows = conn.execute(sql_text(
                "SELECT ticket_id, issue_key, status, execution_kind, review_status, "
                "time_spent_snapshot, run_id, created_at, updated_at "
                "FROM jira_work_lifecycles WHERE ticket_id=:id"
            ), {"id": int(ticket_id)}).mappings().all()
        else:
            rows = conn.execute(sql_text(
                "SELECT ticket_id, issue_key, status, execution_kind, review_status, "
                "time_spent_snapshot, run_id, created_at, updated_at "
                "FROM jira_work_lifecycles ORDER BY updated_at DESC"
            )).mappings().all()

    now = time.time()
    reconciled: list[dict[str, Any]] = []
    seen: set[int] = set()
    with get_session() as db:
        for row in rows:
            tid = int(row["ticket_id"])
            ticket = db.get(KanbanTicket, tid)
            run = _latest_run_for_ticket(db, tid, row.get("run_id"))
            item = reconcile_work_status_item(
                dict(row),
                _ticket_snapshot(db, ticket),
                _run_snapshot(run),
                now=now,
                include_failures=include_failures,
                explicit_ticket=bool(ticket_id),
            )
            seen.add(tid)
            if item:
                reconciled.append(item)

        if not ticket_id:
            live_tickets = (
                db.query(KanbanTicket)
                .filter(KanbanTicket.workflow_status.in_(["running", "waiting", "queued"]))
                .all()
            )
            for ticket in live_tickets:
                if int(ticket.id) in seen:
                    continue
                run = _latest_run_for_ticket(db, int(ticket.id))
                item = reconcile_work_status_item(
                    {"ticket_id": int(ticket.id), "status": ticket.workflow_status or "queued"},
                    _ticket_snapshot(db, ticket),
                    _run_snapshot(run),
                    now=now,
                    include_failures=include_failures,
                )
                if item:
                    reconciled.append(item)

    if not reconciled:
        empty = (
            "No running or queued work right now."
            if not ticket_id
            else f"No live work status for ticket #{ticket_id}."
        )
        if include_failures and not ticket_id:
            empty = "No running, queued, or failed work to show."
        return {
            "success": True,
            "action": "status",
            "spoken_summary": empty,
            "rows": [],
        }

    lines = []
    for item in reconciled:
        kind = item.get("execution_kind") or "pending"
        life = item.get("lifecycle_status") or item["status"]
        lines.append(
            f"#{item['ticket_id']} {item['title']}: {item['status']}"
            f"{'' if life == item['status'] else f' / {life}'}"
            f" ({kind}, age {item['age']}, last activity {item['last_activity']})"
        )
    heading = "Work status"
    if not ticket_id:
        heading = "In flight" if not include_failures else "In flight and failures"
    spoken = heading + ":\n" + "\n".join(lines)
    return {"success": True, "action": "status", "spoken_summary": spoken, "rows": reconciled}


def work_draft(ticket_id: int) -> dict[str, Any]:
    """Show the pending client draft for a ticket, if any."""
    from sqlalchemy import text

    from distr.core.kanban import jira_work_lifecycle as jlife

    jlife.ensure_tables()
    with jlife.engine.connect() as conn:
        row = conn.execute(text(
            "SELECT comment_draft, status, issue_key, outbound_channel FROM jira_work_lifecycles "
            "WHERE ticket_id=:id"
        ), {"id": int(ticket_id)}).mappings().first()
    if not row or not row.get("comment_draft"):
        return {
            "success": False,
            "action": "draft",
            "spoken_summary": f"No client draft waiting on ticket #{ticket_id}.",
        }
    return {
        "success": True,
        "action": "draft",
        "spoken_summary": (
            f"Draft for {row.get('issue_key') or ticket_id} "
            f"({row.get('outbound_channel') or 'client'}, {row.get('status')}):\n\n{row['comment_draft']}"
        ),
        "draft": row["comment_draft"],
    }


def work_send(ticket_id: int, *, chat_id: int | str | None = None) -> dict[str, Any]:
    """Approve send for the pending client draft (same gate as Telegram Send)."""
    from sqlalchemy import text

    from distr.core.kanban import jira_work_lifecycle as jlife

    jlife.ensure_tables()
    with jlife.engine.connect() as conn:
        token = conn.execute(text("""
            SELECT r.token FROM jira_reply_reviews r
            JOIN jira_work_lifecycles l ON l.id=r.lifecycle_id
            WHERE l.ticket_id=:id AND r.status='pending'
            ORDER BY r.created_at DESC LIMIT 1
        """), {"id": int(ticket_id)}).scalar()
    if not token:
        return {
            "success": False,
            "action": "send",
            "spoken_summary": f"No pending client send for ticket #{ticket_id}.",
        }
    result = jlife.handle_telegram_jira_reply(f"jr:{token}:send", chat_id=chat_id)
    return {
        "success": bool(result and "Sent" in str(result.get("text") or "")),
        "action": "send",
        "spoken_summary": (result or {}).get("text") or "Send failed.",
        "result": result,
    }


def work_complete_simulated(
    *,
    ticket_id: int,
    run_id: int = 1,
    result_summary: str = "",
    notify: bool = True,
) -> dict[str, Any]:
    """Mark completion and prepare client review (used by tests and CLI completion hooks)."""
    from distr.core.kanban.jira_work_lifecycle import (
        notify_telegram_jira_review,
        prepare_completed_jira_review,
    )

    review = prepare_completed_jira_review(
        ticket_id=int(ticket_id),
        run_id=int(run_id),
        status="completed",
        result_summary=result_summary,
    )
    if not review:
        return {
            "success": False,
            "action": "complete",
            "spoken_summary": f"No lifecycle for ticket #{ticket_id}, or run was not completed.",
        }
    if notify:
        notify_telegram_jira_review(review)
    return {
        "success": True,
        "action": "complete",
        "spoken_summary": "Work finished. Client draft is ready for Telegram review.",
        "review": review,
    }

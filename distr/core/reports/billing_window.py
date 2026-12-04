"""Billing window anchoring (last invoice date -> today) and Pinned/Tensology project scope."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any


def resolve_pinned_and_tensology_project_ids(get_session) -> list[int]:
    """Return sorted unique project IDs that are pinned or linked to Tensology."""
    from distr.core.db.kanban import KanbanBoard
    from distr.core.db.projects import Project

    ids: set[int] = set()
    with get_session() as db:
        for board in db.query(KanbanBoard).all():
            if getattr(board, "pinned", False) and board.default_project_id:
                ids.add(int(board.default_project_id))
        for proj in db.query(Project).all():
            if getattr(proj, "pinned", False) or getattr(proj, "tensology_project_id", None) or getattr(proj, "client_name", None):
                ids.add(int(proj.id))
    return sorted(ids)


def _extract_latest_invoice_date(payload: Any) -> date | None:
    """Extract the most recent invoice date from a Tensology API payload."""
    items = payload if isinstance(payload, list) else (
        payload.get("invoices") or payload.get("results") or payload.get("items") or []
        if isinstance(payload, dict) else []
    )
    latest: date | None = None
    for row in items:
        if not isinstance(row, dict):
            continue
        raw = row.get("invoice_date") or row.get("issued_at") or row.get("date") or row.get("period_end")
        if not raw:
            continue
        try:
            d = date.fromisoformat(str(raw)[:10])
        except ValueError:
            continue
        if latest is None or d > latest:
            latest = d
    return latest


def resolve_last_invoice_window(get_session, *, project_ids: list[int] | None = None) -> dict[str, Any]:
    """Anchor report window from Tensology's last invoice date to today (SAST)."""
    from distr.core.reports.month import today_sast
    from distr.core.tensology_client import configured_tensology_client

    today = today_sast()
    resolved_projects = list(project_ids) if project_ids is not None else resolve_pinned_and_tensology_project_ids(get_session)
    invoice_date: date | None = None
    source = "month_start_fallback"

    try:
        client = configured_tensology_client()
        if client is not None:
            for attr in ("list_invoices", "get_invoices", "invoices"):
                fn = getattr(client, attr, None)
                if callable(fn):
                    invoice_date = _extract_latest_invoice_date(fn())
                    if invoice_date:
                        source = "tensology_last_invoice"
                        break
    except Exception:
        invoice_date = None

    start_day = invoice_date if (invoice_date and invoice_date <= today) else date(today.year, today.month, 1)
    return {
        "start": start_day.isoformat(),
        "end": today.isoformat(),
        "source": source,
        "project_ids": resolved_projects,
    }


_COMPLETE_LANE_NAMES = {"complete", "completed", "done", "closed", "finished"}


def materialize_completed_tickets_for_blocks(get_session, blocks: list[dict[str, Any]]) -> dict[str, Any]:
    """Create deduplicated tickets in each project's Complete lane for unticketed agent work blocks."""
    import hashlib
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket

    created: list[dict[str, Any]] = []
    reused: list[dict[str, Any]] = []
    skipped = 0

    with get_session() as db:
        boards_by_project: dict[int, KanbanBoard] = {}
        for board in db.query(KanbanBoard).all():
            if board.default_project_id and not getattr(board, "archived", False):
                boards_by_project.setdefault(int(board.default_project_id), board)

        complete_lane_by_board: dict[int, KanbanLane | None] = {}
        for block in blocks or []:
            if block.get("ticket_id"):
                skipped += 1
                continue
            pid = block.get("project_id")
            if not pid:
                skipped += 1
                continue
            board = boards_by_project.get(int(pid))
            if not board:
                skipped += 1
                continue
            if board.id not in complete_lane_by_board:
                lanes = (
                    db.query(KanbanLane)
                    .filter(KanbanLane.board_id == board.id)
                    .order_by(KanbanLane.position.asc(), KanbanLane.id.asc())
                    .all()
                )
                complete_lane_by_board[board.id] = next(
                    (l for l in lanes if str(l.name or "").strip().lower() in _COMPLETE_LANE_NAMES),
                    lanes[-1] if lanes else None,
                )
            lane = complete_lane_by_board[board.id]
            if not lane:
                skipped += 1
                continue

            title = str(block.get("title") or (block.get("descriptions") or [""])[0] or "Completed agent work").strip()
            day = str(block.get("day") or str(block.get("start") or "")[:10])
            digest = hashlib.sha256(f"{pid}:{day}:{title.lower()}".encode()).hexdigest()[:16]
            ext_id = f"report-block:{pid}:{day}:{digest}"

            existing = (
                db.query(KanbanTicket)
                .filter(
                    KanbanTicket.source_provider == "reports_reconcile",
                    KanbanTicket.source_external_id == ext_id,
                    KanbanTicket.merged_into_ticket_id.is_(None),
                )
                .first()
            )
            if existing:
                block["ticket_id"] = existing.id
                reused.append({"id": existing.id, "title": existing.title, "project_id": int(pid)})
                continue

            refs = ", ".join(str(r) for r in (block.get("refs") or [])[:10])
            desc_lines = [
                f"Reconciled work block ({day})",
                f"Start: {block.get('start') or ''}",
                f"End: {block.get('end') or ''}",
            ]
            if refs:
                desc_lines.append(f"Sources: {refs}")
            ticket = KanbanTicket(
                lane_id=lane.id,
                linked_project_id=int(pid),
                title=title[:200],
                description="\n".join(desc_lines),
                source_provider="reports_reconcile",
                source_external_id=ext_id,
            )
            db.add(ticket)
            db.flush()
            block["ticket_id"] = ticket.id
            created.append({"id": ticket.id, "title": ticket.title, "project_id": int(pid), "lane_id": lane.id})
        db.commit()

    return {"success": True, "created": created, "reused": reused, "skipped": skipped}

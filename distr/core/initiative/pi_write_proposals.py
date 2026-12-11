"""Pi write work waits for the owner's approval.

The chat agent's ``pi_agent`` tool used to hand any instruction straight to a Pi
coding session, so code was edited before anyone approved it. Now an instruction
that would change something is filed as a proposal instead:

1. a Backlog ticket on the project's board holds the full instruction (the record
   of what was proposed; nothing runs from Backlog on its own);
2. an Approve / Decline card goes to Telegram (``pw:<ticket>:approve|decline``),
   and the job status line says it is waiting for the owner;
3. the same proposal is mirrored to Tensology's Incoming as its own "decisions" item
   (no second Telegram card from Tensology);
4. only Approve sends that ticket to the project CLI (``send_to_cli``), which runs it
   on the ticket's Development thread with the thread timer running. Decline leaves
   the ticket where it is, untouched otherwise, and dismisses the Tensology item.

A chat ``send_to_cli`` on an existing ticket whose work would change code goes through
the same card (``request_ticket_approval``).

Read-only questions (inspect, find, report, run the tests) still go to Pi at once.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

CALLBACK_KIND = "pw"
_WRITE_RE = re.compile(
    r"\b(implement\w*|fix(?:es|ed|ing)?|chang(?:e|es|ed|ing)|updat(?:e|es|ed|ing)|edit\w*|modif\w*|refactor\w*|"
    r"add(?:s|ed|ing)?|remov\w*|delet\w*|creat\w*|writ(?:e|es|ing)|rewrit\w*|replac\w*|swap\w*|strip\w*|"
    r"renam\w*|commit\w*|push\w*|deploy\w*|merg\w*|migrat\w*|install\w*|upgrad\w*|apply|applied|patch\w*|"
    r"restart\w*|revert\w*|insert\w*|set up|configure\w*)\b",
    re.IGNORECASE,
)
READ_ONLY_PREFIX = (
    "READ ONLY. Inspect and report only: do not modify, create or delete files, do not commit, push or deploy, "
    "do not run migrations, and do not use sudo or change anything on a server. If the task needs a change, "
    "stop and describe the change instead.\n\n"
)
_LOCK = threading.RLock()
_MIRROR_DECISIONS_IN_FLIGHT: set[int] = set()


def is_write_instruction(text: str) -> bool:
    """True when the instruction asks Pi to change something. Ambiguous wording counts as a change."""
    return bool(_WRITE_RE.search(str(text or "")))


def _store_path() -> Path:
    base = Path(os.environ.get("DECISIONS_DB_DIR") or os.path.expanduser("~/.decisions"))
    base.mkdir(parents=True, exist_ok=True)
    return base / "pi_write_proposals.json"


def _load() -> dict[str, Any]:
    try:
        return json.loads(_store_path().read_text())
    except Exception:
        return {}


def _save(state: dict[str, Any]) -> None:
    path = _store_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, default=str))
    tmp.replace(path)


def get(ticket_id: Any) -> dict[str, Any] | None:
    with _LOCK:
        return _load().get(str(int(ticket_id)))


def _title(instruction: str) -> str:
    first = next((ln.strip() for ln in str(instruction).splitlines() if ln.strip()), "Pi change")
    first = re.sub(r"\s+", " ", first)
    return (first[:117] + "...") if len(first) > 120 else first


def _project_board_id(db: Any, project_id: int) -> int | None:
    from distr.core.db.kanban import KanbanBoard

    board = (
        db.query(KanbanBoard)
        .filter(KanbanBoard.default_project_id == int(project_id), KanbanBoard.archived == False)  # noqa: E712
        .order_by(KanbanBoard.id.asc())
        .first()
    )
    return int(board.id) if board is not None else None


def _report(job: str, kind: str, text: str, title: str | None = None) -> None:
    try:
        from distr.core.initiative.job_progress import report

        report(job, kind, text, title=title)
    except Exception:
        logger.debug("job progress report skipped", exc_info=True)


def _default_notify(text: str, markup: dict[str, Any]) -> dict[str, Any]:
    from distr.core.initiative import outcome_flow as of

    ticket_id = markup["inline_keyboard"][0][0]["callback_data"].split(":")[1]
    queued = of.send_telegram(text, reply_markup=markup, require_toggle=False,
                              interaction_token=f"oc-card:pi-write:{ticket_id}")
    return {"ok": False, "queued": bool(queued)}


def _default_post_incoming(payload: dict[str, Any], idempotency_key: str) -> dict[str, Any]:
    from distr.core.tensology_client import create_curated_work_request

    return create_curated_work_request(payload, idempotency_key=idempotency_key)


def _default_dismiss_incoming(tensology_id: int) -> Any:
    from distr.core.tensology_client import decide_work_request

    return decide_work_request(int(tensology_id), "dismiss")


def _default_accept_incoming(tensology_id: int, decisions_ticket_id: int | None = None) -> Any:
    from distr.core.tensology_client import decide_work_request

    return decide_work_request(int(tensology_id), "accept_linked", decisions_ticket_id=decisions_ticket_id)


def _default_edit_card(text: str, message_id: Any, chat_id: Any, *, ticket_id=None) -> dict[str, Any] | bool:
    if not message_id:
        return False
    from distr.core.initiative import outcome_flow as of

    queued = of.edit_telegram(text, message_id=message_id, chat_id=chat_id, require_toggle=False,
                              interaction_token=f"oc-card:pi-write-edit:{ticket_id}")
    return {"queued": bool(queued), "ok": False} if queued else False


def _as_telegram_id(value: Any) -> int | None:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _remember_card(ticket_id: int, message_id: Any = None, chat_id: Any = None) -> None:
    mid, cid = _as_telegram_id(message_id), _as_telegram_id(chat_id)
    if mid is None and cid is None:
        return
    with _LOCK:
        state = _load()
        rec = state.get(str(ticket_id))
        if rec is None:
            return
        if mid is not None:
            rec["telegram_message_id"] = mid
            rec["card_delivery"] = "sent"
        if cid is not None:
            rec["telegram_chat_id"] = cid
        _save(state)


def _resolve_card(rec: dict[str, Any] | None, ticket_id: int, *, text: str,
                  telegram_message_id: Any = None, telegram_chat_id: Any = None) -> dict[str, Any]:
    """Edit the Approve / Decline card to show it is handled, and drop its buttons."""
    mid = _as_telegram_id(telegram_message_id) or _as_telegram_id((rec or {}).get("telegram_message_id"))
    cid = _as_telegram_id(telegram_chat_id) or _as_telegram_id((rec or {}).get("telegram_chat_id"))
    _remember_card(ticket_id, mid, cid)
    out: dict[str, Any] = {"text": text, "reply_markup": {"inline_keyboard": []}}
    current = get(ticket_id) or {}
    if current.get("card_resolved") or current.get("card_edit_delivery") == "queued":
        out.update(suppress=True, edit_message_id=mid)
        return out
    edited = queued = False
    _set_delivery(ticket_id, card_text=text, card_resolved=False, card_edit_delivery="queued")
    try:
        result = _default_edit_card(text, mid, cid, ticket_id=ticket_id) if mid else False
        queued = isinstance(result, dict) and bool(result.get("queued"))
        edited = result is True or (isinstance(result, dict) and result.get("ok") is True and not queued)
    except Exception:
        logger.warning("pi write proposal: could not edit Telegram card for ticket %s", ticket_id)
    receipt = (get(ticket_id) or {}).get("card_edit_delivery")
    if receipt == "sent":
        edited, queued = True, False
    elif receipt == "failed":
        queued = False
    _set_delivery(ticket_id, card_text=text, card_resolved=edited,
                  card_edit_delivery="sent" if edited else "queued" if queued else "failed")
    if edited or queued:
        out.update(suppress=True, edit_message_id=mid)
    return out


def record_card_edit(ticket_id: int, message_id=None, chat_id=None, *, failed=False) -> None:
    rec = get(ticket_id) or {}
    if not rec.get("card_text"):
        return
    if failed and rec.get("card_resolved"):
        return
    if message_id is not None and _as_telegram_id(message_id) != rec.get("telegram_message_id"):
        return
    if chat_id is not None and _as_telegram_id(chat_id) != rec.get("telegram_chat_id"):
        return
    _set_delivery(ticket_id, card_resolved=not failed, card_edit_delivery="failed" if failed else "sent")


def _mirror_to_incoming(ticket_id: int, project_id: int, title: str, instruction: str,
                        post: Callable[[dict[str, Any], str], dict[str, Any]]) -> None:
    """Put the proposal in Tensology's Incoming too (its own "decisions" item). Best effort; never raises.
    Tensology sends no second Telegram card for it: the Decisions card above is the one to answer."""
    try:
        data = post({
            "origin": "decisions", "origin_ref": f"decisions-ticket-{ticket_id}",
            "decisions_project_id": int(project_id), "title": title, "instruction": str(instruction).strip(),
            "description": (f"Proposed in Decisions as ticket #{ticket_id}. Nothing has been changed. "
                            "Approve or decline it in Decisions."),
            "kind": "pi_write", "priority": "medium",
            "rationale": "Raised from a Decisions chat; waiting for the owner's approval.",
        }, f"pi-write-{ticket_id}") or {}
        tensology_id = _as_telegram_id(data.get("id")) if isinstance(data, dict) else None
        with _LOCK:
            state = _load()
            if str(ticket_id) in state and tensology_id is not None:
                state[str(ticket_id)]["tensology_id"] = int(tensology_id)
                state[str(ticket_id)]["mirror_delivery"] = "sent"
                _save(state)
        logger.info("pi write proposal mirrored to Tensology Incoming: ticket=%s tensology_id=%s", ticket_id, tensology_id)
    except Exception:
        logger.warning("pi write proposal: Tensology Incoming mirror failed for ticket %s", ticket_id, exc_info=True)


def _wants(ticket_id: int, title: str, project_name: str, *, filed: bool, from_lane: str | None) -> str:
    """What I want to do, in the words I say it: which ticket, which lane change, and that Pi will start on it."""
    from distr.core.initiative.approval_notice import ticket_label

    label = ticket_label(ticket_id, title, closed=True)
    where = f" in {project_name}" if project_name else ""
    if filed:
        return f"file {label} in the {project_name or 'project'} Backlog, move it to In Progress and start Pi on it"
    start = f" from {from_lane}" if from_lane and from_lane.lower() != "in progress" else ""
    return f"move {label}{start} to In Progress and start Pi on it{where}"


def ask_for(ticket_id: int, title: str, project_name: str, *, filed: bool = False, from_lane: str | None = None,
            surface: str = "remote",
            rationale: str = "so I want your okay before it changes code") -> str:
    """The proposal request includes the ticket, proposed action, reason and response options."""
    from distr.core.initiative.approval_notice import compose_ask

    return compose_ask(_wants(ticket_id, title, project_name, filed=filed, from_lane=from_lane),
                       why=rationale, surface=surface)[0]


def _ticket_lane_name(ticket_id: int) -> str | None:
    try:
        from distr.core.db import get_session
        from distr.core.db.kanban import KanbanLane, KanbanTicket

        with get_session() as db:
            row = (db.query(KanbanLane.name).join(KanbanTicket, KanbanTicket.lane_id == KanbanLane.id)
                   .filter(KanbanTicket.id == int(ticket_id)).first())
            return str(row[0]) if row else None
    except Exception:
        return None


def _announce(ticket_id: int, project_id: int, project_name: str, title: str, instruction: str, *,
              source_chat_id: int | None, notify: Callable[[str, dict[str, Any]], bool | dict[str, Any]] | None,
              post_incoming: Callable[[dict[str, Any], str], dict[str, Any]] | None, sync: bool,
              filed: bool = False, from_lane: str | None = None) -> bool:
    """Record the pending proposal, send the Approve / Decline card and mirror it to Tensology Incoming.
    The card always goes to Telegram. The request goes to the active surface once, unless the
    chat that raised it is already answering him."""
    with _LOCK:
        state = _load()
        state[str(ticket_id)] = {"status": "pending", "project_id": int(project_id), "project": project_name,
                                 "title": title, "source_chat_id": source_chat_id, "created": time.time(),
                                 "instruction": instruction, "filed": filed, "from_lane": from_lane,
                                 "card_delivery": "failed", "mirror_delivery": "failed",
                                 "approval_key": f"pi-write-dispatch-{ticket_id}"}
        _save(state)
    _deliver_card(ticket_id, notify=notify)
    args = (ticket_id, project_id, title, instruction, post_incoming or _default_post_incoming)
    def mirror():
        _mirror_to_incoming(*args)
        _sync_decision_mirror(ticket_id)
        _notify_ready(ticket_id)
    if sync:
        mirror()
    else:
        threading.Thread(target=mirror, name=f"pi-write-incoming-{ticket_id}", daemon=True).start()
    _report(f"ticket:{ticket_id}", "proposal", f"ticket #{ticket_id} in {project_name}", title=title)
    _report(f"ticket:{ticket_id}", "waiting", "your approval; delivery status is recorded on the proposal", title=title)
    return (get(ticket_id) or {}).get("card_delivery") == "sent"


def _deliver_card(ticket_id: int, *, notify=None) -> None:
    with _LOCK:
        rec = get(ticket_id) or {}
        if rec.get("status") != "pending" or rec.get("card_delivery") != "failed" or not rec.get("instruction"):
            return
        markup = {"inline_keyboard": [[
            {"text": "Approve", "callback_data": f"pw:{ticket_id}:approve"},
            {"text": "Decline", "callback_data": f"pw:{ticket_id}:decline"},
        ]]}
        card = (ask_for(ticket_id, rec["title"], rec["project"], filed=rec.get("filed", False),
                        from_lane=rec.get("from_lane"), surface="telegram")
                + f"\n\n{rec['instruction'][:1500]}\n\nNothing has been changed yet.")
        # Persist before transport; a delayed receipt must never trigger a duplicate card.
        _set_delivery(ticket_id, card_delivery="queued")
        try:
            result = (notify or _default_notify)(card, markup)
            if isinstance(result, dict) and result.get("ok") and _as_telegram_id(result.get("message_id")):
                _remember_card(ticket_id, result.get("message_id"), result.get("chat_id"))
            elif not (isinstance(result, dict) and result.get("queued")):
                _set_delivery(ticket_id, card_delivery="failed")
        except Exception:
            _set_delivery(ticket_id, card_delivery="failed")
            logger.warning("pi write proposal: Telegram card failed for ticket %s", ticket_id)


def _set_delivery(ticket_id: int, **fields) -> None:
    with _LOCK:
        state = _load()
        if str(ticket_id) in state:
            state[str(ticket_id)].update(fields)
            _save(state)


def record_card_delivery(ticket_id: int, message_id=None, chat_id=None, *, failed=False) -> None:
    if failed:
        if (get(ticket_id) or {}).get("card_delivery") != "sent":
            _set_delivery(ticket_id, card_delivery="failed")
        return
    _remember_card(ticket_id, message_id, chat_id)
    rec = get(ticket_id) or {}
    if rec.get("card_text"):
        _resolve_card(rec, ticket_id, text=rec["card_text"])
    _notify_ready(ticket_id)


def _proposal_ask(ticket_id: int) -> str:
    rec = get(ticket_id) or {}
    if rec.get("card_delivery") == "sent":
        text = ask_for(ticket_id, rec["title"], rec["project"], filed=rec.get("filed", False),
                       from_lane=rec.get("from_lane"))
    else:
        text = (f"Ticket {ticket_id}, {rec.get('title', '')}, is waiting for your approval before it changes code. "
                "Telegram card delivery is unconfirmed. Say approve or decline here.")
    if rec.get("mirror_delivery") != "sent":
        text += " The Tensology copy is waiting for delivery."
    return text


def _notify_ready(ticket_id: int) -> None:
    from distr.core.initiative.approval_notice import ask_once, primary_surface

    rec = get(ticket_id) or {}
    if rec.get("status") != "pending" or rec.get("card_delivery") != "sent" or rec.get("mirror_delivery") != "sent":
        return
    if _stale_reason(rec, ticket_id):
        from distr.core.initiative.approval_notice import expire_stale_approvals
        expire_stale_approvals()
        return
    if primary_surface() == "telegram":
        return  # The confirmed card is the ask on Telegram.
    ask_once(f"pi-write-dispatch-{ticket_id}", _proposal_ask(ticket_id), deliver=rec.get("source_chat_id") is None,
             data={"ticket_id": ticket_id, "ticket_title": rec.get("title")})


def _sync_decision_mirror(ticket_id: int) -> None:
    with _LOCK:
        rec = get(ticket_id) or {}
        status = rec.get("status")
        tensology_id = rec.get("tensology_id")
        if not tensology_id or rec.get("mirror_decision") == status or ticket_id in _MIRROR_DECISIONS_IN_FLIGHT:
            return
        if status in {"declined", "expired"}:
            send = _default_dismiss_incoming
            args = (int(tensology_id),)
        elif status == "approved" and rec.get("dispatched"):
            send = _default_accept_incoming
            args = (int(tensology_id), ticket_id)
        else:
            return
        _MIRROR_DECISIONS_IN_FLIGHT.add(ticket_id)
    try:
        result = send(*args)
        if not result or (isinstance(result, dict) and (result.get("ok") is False or result.get("status") == "failed")):
            return
        _set_delivery(ticket_id, mirror_decision=status)
    except Exception:
        logger.warning("pi write proposal: mirror decision pending for ticket %s", ticket_id)
    finally:
        with _LOCK:
            _MIRROR_DECISIONS_IN_FLIGHT.discard(ticket_id)


def retry_deliveries(*, notify=None, post_incoming=None) -> None:
    """Retry known failures; queued cards wait for their correlated relay receipt."""
    from distr.core.initiative.approval_notice import expire_stale_approvals
    expire_stale_approvals()
    for key in list(_load()):
        tid = int(key)
        rec = get(tid) or {}
        if rec.get("status") == "pending" and not _stale_reason(rec, tid):
            _deliver_card(tid, notify=notify)
        if rec.get("mirror_delivery") == "failed" and rec.get("status") in {"pending", "approved"}:
            _mirror_to_incoming(tid, rec["project_id"], rec["title"], rec["instruction"],
                                post_incoming or _default_post_incoming)
        _sync_decision_mirror(tid)
        rec = get(tid) or {}
        if rec.get("card_text") and not rec.get("card_resolved"):
            _resolve_card(rec, tid, text=rec["card_text"])
        _notify_ready(tid)


def file_write_proposal(project_id: int, project_name: str, instruction: str, *,
                        source_chat_id: int | None = None,
                        source_request_quote: str | None = None, source_turn_id: Any = None,
                        notify: Callable[[str, dict[str, Any]], bool | dict[str, Any]] | None = None,
                        post_incoming: Callable[[dict[str, Any], str], dict[str, Any]] | None = None,
                        _sync: bool = False) -> dict[str, Any]:
    """File the proposal (Backlog ticket + Telegram card + Tensology Incoming). Never runs anything. Never raises."""
    try:
        from distr.core.db import get_session
        from distr.core.db.kanban import KanbanTicket
        from distr.core.kanban.lifecycle import ensure_delivery_lanes

        from distr.core.work_intake.service import current_request_source, request_precondition_error, record_ticket_request

        source = {"source_request_quote": source_request_quote, "source_turn_id": source_turn_id}
        if source_request_quote is None and source_turn_id is None:
            source = current_request_source(source_chat_id)
        error = request_precondition_error(source.get("source_request_quote"), source.get("source_turn_id"))
        if error:
            return {"status": "blocked", "message": error}
        title = _title(instruction)
        with get_session() as db:
            board_id = _project_board_id(db, int(project_id))
            if board_id is None:
                return {"status": "blocked", "message": (
                    f"Not started: {project_name} has no board to file the proposal on, so nothing was changed. "
                    "Link a board to the project first.")}
            backlog = ensure_delivery_lanes(db, board_id)["Backlog"]
            max_pos = max([int(t.position or 0) for t in backlog.tickets] or [0])
            ticket = KanbanTicket(
                lane_id=int(backlog.id),
                title=title,
                description=str(instruction).strip(),
                linked_project_id=int(project_id),
                position=max_pos + 1,
                send_to_cli=False,
                context_notes=("Proposal from chat (pi_agent). Waiting for the owner's approval; nothing has been "
                               "changed. Approve on the Telegram card to start it."),
            )
            record_ticket_request(ticket, source["source_request_quote"], source["source_turn_id"])
            db.add(ticket)
            db.commit()
            ticket_id = int(ticket.id)
        sent = _announce(ticket_id, project_id, project_name, title, instruction, source_chat_id=source_chat_id,
                         notify=notify, post_incoming=post_incoming, sync=_sync, filed=True)
        logger.info("pi write proposal filed: ticket=%s project=%s card_sent=%s", ticket_id, project_id, sent)
        ask = _proposal_ask(ticket_id)
        tail = "" if sent else " (Telegram card delivery has not been confirmed.)"
        return {"status": "proposed", "ticket_id": ticket_id, "card_sent": sent, "say_this": ask, "message": (
            f"Filed as ticket #{ticket_id} in {project_name} Backlog. Nothing has been changed. "
            f"Tell the user this: \"{ask}\" If they say approve or decline, call kanban_ticket "
            f"approve_proposal or decline_proposal with ticket_id {ticket_id}. Do not start it any other way.{tail}")}
    except Exception as exc:
        logger.warning("pi write proposal could not be filed", exc_info=True)
        return {"status": "failed", "message": f"Not started: the proposal could not be filed ({type(exc).__name__}). Nothing was changed."}


def request_ticket_approval(ticket_id: int, project_id: int, project_name: str, title: str, instruction: str, *,
                            source_chat_id: int | None = None,
                            source_request_quote: str | None = None, source_turn_id: Any = None,
                            notify: Callable[[str, dict[str, Any]], bool | dict[str, Any]] | None = None,
                            post_incoming: Callable[[dict[str, Any], str], dict[str, Any]] | None = None,
                            _sync: bool = False) -> dict[str, Any]:
    """An existing ticket was sent to the CLI from chat and its work would change code: hold it for the
    same Approve / Decline card instead of starting it. One card per ticket while it waits. Never raises."""
    try:
        tid = int(ticket_id)
        from distr.core.db import get_session
        from distr.core.db.kanban import KanbanTicket
        from distr.core.work_intake.service import (current_request_source, request_precondition_error,
                                                  record_ticket_request, ticket_request_source)

        with get_session() as db:
            ticket = db.get(KanbanTicket, tid)
            if ticket is None:
                return {"status": "blocked", "message": "The ticket no longer exists."}
            source = ticket_request_source(ticket)
            if not source:
                source = ({"source_request_quote": source_request_quote, "source_turn_id": source_turn_id}
                          if source_request_quote is not None or source_turn_id is not None
                          else current_request_source(source_chat_id, session=db))
            error = request_precondition_error(source.get("source_request_quote"), source.get("source_turn_id"))
            if error:
                return {"status": "blocked", "message": error}
            record_ticket_request(ticket, source["source_request_quote"], source["source_turn_id"])
            db.commit()
        existing = get(tid)
        if existing and existing.get("status") == "pending":
            return {"status": "waiting", "ticket_id": tid, "message": (
                _proposal_ask(tid) + " Nothing was started. Do not ask again.")}
        name = str(title or f"Ticket #{tid}")[:120]
        lane = _ticket_lane_name(tid)
        sent = _announce(tid, project_id, project_name, name, instruction, source_chat_id=source_chat_id,
                         notify=notify, post_incoming=post_incoming, sync=_sync, from_lane=lane)
        logger.info("send_to_cli held for approval: ticket=%s project=%s card_sent=%s", tid, project_id, sent)
        ask = _proposal_ask(tid)
        tail = "" if sent else " (Telegram card delivery has not been confirmed.)"
        return {"status": "proposed", "ticket_id": tid, "card_sent": sent, "say_this": ask, "message": (
            f"Nothing was started. Tell the user this: \"{ask}\" If they say approve or decline, "
            f"call kanban_ticket approve_proposal or decline_proposal with ticket_id {tid}. "
            f"Do not start it any other way.{tail}")}
    except Exception as exc:
        logger.warning("send_to_cli approval request failed for ticket %s", ticket_id, exc_info=True)
        return {"status": "failed", "message": f"Not started: the approval card could not be prepared ({type(exc).__name__})."}


def _stale_reason(rec: dict[str, Any], ticket_id: int) -> str:
    """Why this pending proposal is stale right now (empty when it is still live)."""
    from distr.core.initiative import approval_notice as an

    created = float(rec.get("created") or 0)
    if created and time.time() - created > an.STALE_APPROVAL_S:
        return f"waiting more than {int(an.STALE_APPROVAL_S // 3600)}h"
    if ticket_id in an._closed_ticket_ids():
        return "its ticket is closed or deprecated"
    return ""


def _retire_expired(ticket_id: int, rec: dict[str, Any], *, edit_card: bool = True) -> None:
    """Retire a stale proposal: close the live card (buttons gone) and dismiss the Tensology mirror.

    Never sends a new ask. ``edit_card=False`` is used when the caller is already editing the card."""
    if edit_card:
        _resolve_card(rec, ticket_id, text=(
            f"Expired. Ticket #{ticket_id} is no longer waiting ({rec.get('expired_reason') or 'stale'}); "
            "nothing was changed. This card is closed."))
    _sync_decision_mirror(ticket_id)


def execution_freshness_error(ticket_id: int) -> str:
    rec = get(ticket_id)
    if not rec:
        return ""
    if rec.get("status") not in {"pending", "approved"}:
        return "The proposal is no longer approved or pending."
    return _stale_reason(rec, ticket_id)


def decide(ticket_id: Any, decision: str, *, source: str = "telegram",
           telegram_message_id: Any = None, telegram_chat_id: Any = None) -> dict[str, Any]:
    """Apply Approve or Decline from any surface: the Telegram card, Tensology Incoming, or voice /
    text on the remote app (``source`` = "telegram" | "tensology" | "remote" | "desktop"). Dispatch at most once.
    When it was settled somewhere other than where he is now, tell him there, in one line."""
    try:
        tid = int(ticket_id)
    except (TypeError, ValueError):
        return {"text": "That proposal reference is not valid. Nothing changed."}
    _remember_card(tid, telegram_message_id, telegram_chat_id)
    before = (get(tid) or {}).get("status")
    result = _decide(tid, decision)
    after = get(tid) or {}
    if before == "pending" and after.get("status") in {"approved", "declined"}:
        try:
            from distr.core.initiative.approval_notice import announce_decision

            announce_decision(approved=after["status"] == "approved", ticket_id=ticket_id,
                              title=str(after.get("title") or ""), source=source,
                              key=f"pi-write-dispatch-{ticket_id}", started=bool(after.get("started")))
        except Exception:
            logger.debug("pi write proposal: could not tell the other surfaces", exc_info=True)
    return result


def _decide(ticket_id: Any, decision: str) -> dict[str, Any]:
    """Claim exactly one proposal.

    The staleness check and the status change happen under the one store lock, so an old Telegram button,
    a remote / desktop voice line and Tensology cannot each win, and a stale one never dispatches."""
    if decision not in {"approve", "decline"}:
        return {"text": "Choose Approve or Decline on the proposal card."}
    try:
        tid = int(ticket_id)
    except (TypeError, ValueError):
        return {"text": "That proposal reference is not valid. Nothing changed."}
    stale = ""
    with _LOCK:
        state = _load()
        rec = state.get(str(tid))
        if rec is None:
            return {"text": "I don't have that proposal. Nothing changed."}
        if rec.get("status") != "pending":
            text = f"Handled. Ticket #{tid} was already {rec.get('status')}. This card is closed."
            return _resolve_card(rec, tid, text=text)
        stale = _stale_reason(rec, tid)
        if stale:
            rec["status"] = "expired"
            rec["expired_at"] = time.time()
            rec["expired_reason"] = stale
        else:
            rec["status"] = "approved" if decision == "approve" else "declined"
            rec["decided"] = time.time()
            rec["dispatch_key"] = f"pi-write-dispatch-{tid}"
        state[str(tid)] = rec
        _save(state)
    if stale:
        # Already marked expired under the lock; close the card and retire the mirror without dispatching.
        _retire_expired(tid, rec, edit_card=False)
        logger.info("pi write proposal stale decision refused: ticket=%s reason=%s", tid, stale)
        return _resolve_card(rec, tid, text=(
            f"Expired ({stale}). Ticket #{tid} was not started and nothing was changed. This card is closed."))
    title = rec.get("title") or f"ticket #{tid}"
    if decision == "decline":
        _report(f"ticket:{tid}", "done", "declined; nothing started", title=title)
        logger.info("pi write proposal declined: ticket=%s", tid)
        _sync_decision_mirror(tid)
        return _resolve_card(rec, tid, text=(
            f"Declined. Ticket #{tid} was not started and nothing was changed. This card is closed."))
    logger.info("pi write proposal approved: ticket=%s key=pi-write-dispatch-%s", tid, tid)
    try:
        from distr.core.agent.tools.integrations.kanban_ticket import KanbanTicketTool

        out = KanbanTicketTool()._action_send_to_cli(tid, approved=True, structured=True)
        if not isinstance(out, dict) or out.get("status") not in {"accepted", "queued"}:
            raise RuntimeError("Dispatch was not accepted")
    except Exception:
        logger.warning("pi write proposal: start failed for ticket %s", tid, exc_info=True)
        with _LOCK:
            state = _load()
            if str(tid) in state:
                state[str(tid)]["status"] = "pending"
                state[str(tid)].pop("dispatch_key", None)
                _save(state)
        return {"text": f"Approved, but ticket #{tid} could not be started. It is still waiting; try Approve again."}
    with _LOCK:
        state = _load()
        if str(tid) in state:
            state[str(tid)]["dispatched"] = True
            state[str(tid)]["dispatch_status"] = out["status"]
            state[str(tid)]["started"] = bool(out.get("started"))
            state[str(tid)]["dispatched_at"] = time.time()
            _save(state)
            rec = state[str(tid)]
    _sync_decision_mirror(tid)
    spoken = str(out.get("message") or "Queued, waiting on execution startup.").split("\n", 1)[0].strip()
    text = f"Approved. {spoken}"
    if "This card is closed." not in text:
        text = text.rstrip(".") + ". This card is closed."
    return _resolve_card(rec, tid, text=text)


def _ticket_for_remote_event(event: dict[str, Any]) -> int | None:
    raw = event.get("request_id") if event.get("request_id") is not None else event.get("id")
    try:
        tensology_id = int(raw) if raw not in (None, "") else None
    except (TypeError, ValueError):
        tensology_id = None
    thread = str(event.get("thread_id") or event.get("source_thread_id") or "")
    with _LOCK:
        state = _load()
        if tensology_id is not None:
            for key, rec in state.items():
                if isinstance(rec, dict) and rec.get("tensology_id") == tensology_id:
                    try:
                        return int(key)
                    except (TypeError, ValueError):
                        return None
        match = re.fullmatch(r"decisions:decisions-ticket-(\d+)", thread)
        if match and match.group(1) in state:
            return int(match.group(1))
    return None


def handle_remote_decision(event: Any) -> dict[str, Any] | None:
    """A Tensology Incoming decision on a Decisions-origin proposal: resolve the card and dispatch once.

    Approve / send marks the local proposal approved and starts the existing ticket if it has not
    already been started. Dismiss leaves it declined. Unknown events are ignored. Never raises.
    """
    try:
        if not isinstance(event, dict):
            return None
        tid = _ticket_for_remote_event(event)
        if tid is None:
            return None
        status = str(event.get("status") or "").strip().lower()
        if status == "dismissed":
            return decide(tid, "decline", source="tensology")
        if status in {"approved", "sent_to_decisions"}:
            return decide(tid, "approve", source="tensology")
        return None
    except Exception:
        logger.warning("pi write proposal: remote decision failed", exc_info=True)
        return None

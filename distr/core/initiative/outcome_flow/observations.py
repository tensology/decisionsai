"""WhatsApp activity, project observations, and link observations."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from datetime import datetime, timedelta
from typing import Any

logger = logging.getLogger("distr.core.initiative.outcome_flow")


def whatsapp_activity_text(hours: int = 24, limit: int = 8) -> str:
    """Plain summary of recent WhatsApp messages and the project each chat is linked to."""
    from distr.core.db import WhatsAppMessage, WhatsAppPhoneLink, get_session
    from distr.core.db.kanban import KanbanBoard
    from distr.core.incoming.project_links import project_links

    remote = {str(row.get("source_thread_id")): row for row in project_links() or []
              if isinstance(row, dict) and row.get("source") == "whatsapp"}
    ignored = ignored_project_names()
    since = int(time.time()) - hours * 3600
    chats: dict[str, dict[str, Any]] = {}
    with get_session() as db:
        boards: dict[str, list[str]] = {}
        for jid, name in db.query(WhatsAppPhoneLink.phone_jid, KanbanBoard.name).join(
                KanbanBoard, KanbanBoard.id == WhatsAppPhoneLink.board_id):
            boards.setdefault(str(jid), []).append(str(name))
        rows = db.query(WhatsAppMessage.jid, WhatsAppMessage.from_me, WhatsAppMessage.text,
                        WhatsAppMessage.caption, WhatsAppMessage.media_type,
                        WhatsAppMessage.whatsapp_timestamp).filter(
            WhatsAppMessage.whatsapp_timestamp >= since).order_by(WhatsAppMessage.whatsapp_timestamp).all()
    for jid, from_me, text, caption, media_type, ts in rows:
        chat = chats.setdefault(str(jid), {"count": 0, "last": None, "last_ts": 0})
        chat["count"] += 1
        if not from_me:
            chat["last"] = text or caption or (f"[{media_type}]" if media_type else "")
            chat["last_ts"] = int(ts or 0)
    linked, unlinked = [], 0
    for jid, chat in sorted(chats.items(), key=lambda item: -item[1]["last_ts"]):
        link = remote.get(jid) or {}
        if link.get("is_archived"):
            continue
        projects = [str(p.get("name") or "") for p in link.get("projects") or [] if isinstance(p, dict)]
        projects = [name for name in projects if name and name.lower() not in ignored]
        board_names = sorted(set(boards.get(jid, [])))
        if not projects and not board_names:
            unlinked += 1
            continue
        label = str(link.get("label") or "a linked chat")
        where = ", ".join(projects) if projects else f"{', '.join(board_names)} board only, not linked to a project"
        line = f"- {label} ({where}): {chat['count']} message{'s' if chat['count'] != 1 else ''}"
        if chat["last"] is not None:
            line += f", latest from them at {_clock(chat['last_ts'])}: \u201c{_preview(chat['last'], 120)}\u201d"
        else:
            line += ", none from them"
        linked.append(line)
    if not linked:
        lines = [f"No messages in the last {hours} hours from WhatsApp chats linked to a project."]
    else:
        lines = [f"WhatsApp, last {hours} hours:", *linked[:limit]]
    if unlinked:
        lines.append(f"{unlinked} other chat{'s' if unlinked != 1 else ''} had messages but "
                     f"{'aren' if unlinked != 1 else 'isn'}'t linked to a project.")
    return "\n".join(lines)


def _whatsapp_evidence() -> str:
    try:
        return whatsapp_activity_text()
    except Exception:
        logger.warning("outcome_flow: WhatsApp activity read failed", exc_info=True)
        return "I couldn't read the WhatsApp messages just now."


def whatsapp_overview() -> dict[str, Any]:
    """Asked to check WhatsApp: recent linked messages, their projects, and waiting proposals."""
    proposals = proposals_overview(evidence=False)
    out = {"ack": "Okay, checking WhatsApp now.",
           "text": humanize(_whatsapp_evidence() + "\n\n" + proposals["text"], max_len=3500)}
    if proposals.get("reply_markup"):
        out["reply_markup"] = proposals["reply_markup"]
    return out


def proposals_overview(*, evidence: bool = True) -> dict[str, Any]:
    try:
        rows = _pending_proposals()
    except Exception:
        logger.warning("outcome_flow: proposal list failed", exc_info=True)
        return {"text": "I couldn't reach Incoming just now. Give it a moment and ask me again."}
    if not rows:
        text = "No proposals are waiting for your decision in Incoming right now."
        if evidence:
            text += "\n\n" + _whatsapp_evidence()
        return {"text": humanize(text, max_len=3500)}
    lines = [f"Here's what's come in ({len(rows)}):", ""]
    buttons: list[list[tuple[str, str]]] = []
    for i, proposal in enumerate(rows, 1):
        title = _preview(proposal.get("title") or "Untitled request", 90)
        src = source_label(normalize_source(proposal.get("source"), proposal.get("provider")))
        project = str(proposal.get("project_name") or "").strip()
        lines.append(f"{i}. {title} ({src}{', ' + project if project else ''})")
        h = _proposal_key_hash(proposal)
        buttons.append([(f"Accept {i}", f"ip:{h}:accept"), (f"Decline {i}", f"ip:{h}:decline")])
    lines += ["", "Accept starts the work now and I'll keep you posted. Decline sets it aside, and nothing is "
                  "sent to anyone."]
    return {"text": humanize("\n".join(lines), max_len=3500), "reply_markup": _kb(*buttons)}


def decide_proposal(key_hash: str, decision: str, *, chat_id: Any = None) -> dict[str, Any]:
    from distr.core.incoming.telegram_updates import _recipient_id

    if decision not in {"accept", "decline"}:
        return {"text": "Choose Accept or Decline on the proposal card."}
    recipient = _recipient_id(chat_id)
    if recipient is None:
        return {"text": "Review the proposal in your paired private Telegram chat. Nothing changed."}
    try:
        rows = _pending_proposals(limit=50)
    except Exception:
        return {"text": "I couldn't reach Incoming just now, so nothing changed. Try again in a moment."}
    match = next((p for p in rows if _proposal_key_hash(p) == key_hash), None)
    if match is None:
        return {"text": "That proposal changed or has already been handled. Ask for proposals to review the current list."}
    title = _preview(match.get("title") or "that request", 90)
    try:
        if decision == "accept":
            from distr.core.incoming.proposals import create_proposal_thread

            chat_id = create_proposal_thread(match, start_work=True, require_review=True, telegram_chat_id=recipient)
            queued = False
            try:
                from distr.core.chat import _chat_params
                from distr.core.db import Chat, get_session

                with get_session() as db:
                    chat = db.get(Chat, int(chat_id))
                    receipt = (_chat_params(chat.params).get("incoming_proposal_handoff") or {}) if chat is not None else {}
                    queued = bool(receipt.get("start_pending")) and not bool(receipt.get("started"))
            except Exception:
                queued = False
            audit("proposal_accepted_from_telegram", title=title, key_hash=key_hash)
            if queued:
                return {"text": f"Queued \u201c{title}\u201d behind the current project work; I'll start it as soon as the workspace is free."}
            return {"text": f"Great, I've started work on \u201c{title}\u201d."}
        from distr.core.incoming.proposals import dismiss_proposal

        dismiss_proposal(match)
        audit("proposal_declined_from_telegram", title=title, key_hash=key_hash)
        return {"text": f"Done, I've set \u201c{title}\u201d aside."}
    except Exception as exc:
        logger.warning("outcome_flow: proposal %s failed", decision, exc_info=True)
        return {"text": f"I couldn't {'start' if decision == 'accept' else 'set aside'} \u201c{title}\u201d just now. "
                        "It's still waiting in Incoming."}


# ---------------------------------------------------------------------------
# Projects: ignored + pinned + recommendations report
# ---------------------------------------------------------------------------

def ignored_project_ids() -> set[int]:
    try:
        from distr.core.db import get_session
        from distr.core.db.projects import Project

        with get_session() as db:
            return {int(p.id) for p in db.query(Project).filter(Project.agent_ignored.is_(True)).all()}
    except Exception:
        return set()


def ignored_project_names() -> set[str]:
    try:
        from distr.core.db import get_session
        from distr.core.db.projects import Project

        with get_session() as db:
            return {str(p.name).strip().lower() for p in db.query(Project).filter(Project.agent_ignored.is_(True)).all()}
    except Exception:
        return set()


def pinned_board_ids() -> list[int]:
    try:
        from distr.core.workflow.development_sidebar import load_pinned_boards

        keys = load_pinned_boards(migrate=False) or []
    except Exception:
        return []
    out = []
    for key in keys:
        if str(key).startswith("decisions:"):
            try:
                out.append(int(str(key).split(":", 1)[1]))
            except ValueError:
                continue
    return out


# ---------------------------------------------------------------------------
# Own outcomes: how I keep the owner posted (Telegram / WhatsApp / voice / log)
# ---------------------------------------------------------------------------

OWN_CHANNELS = ("telegram", "whatsapp", "voice", "log")
_PROGRESS_SKIP_KINDS = {"initiative_suggestion"}


def own_channel_choice(settings: dict[str, Any]) -> str:
    """Chosen Own-outcomes update channel. Unset = Telegram if it's on, else log only."""
    raw = str(settings.get("initiative_own_channel") or "").strip().lower()
    if raw in OWN_CHANNELS:
        return raw
    return "telegram" if telegram_allowed(settings) else "log"


def owner_whatsapp_jid(settings: dict[str, Any]) -> str:
    """The owner's own WhatsApp chat ("Message yourself"). Empty when not set."""
    raw = str(settings.get("initiative_owner_whatsapp") or "").strip()
    if raw.endswith("@s.whatsapp.net"):
        return raw
    digits = re.sub(r"\D", "", raw)
    return f"{digits}@s.whatsapp.net" if len(digits) >= 8 else ""


def _speak(text: str) -> bool:
    from distr.core.signals import speak_text_directly_event_queue

    try:
        return bool(speak_text_directly_event_queue(text, source="background:outcome_flow"))
    except TypeError:
        return bool(speak_text_directly_event_queue(text))


def _whatsapp_to_owner(jid: str, text: str) -> bool:
    from distr.core.integrations.whatsapp.relay_client import send_message_via_relay

    result = send_message_via_relay(jid=jid, text=text) or {}
    return bool(result.get("success"))


def notify_owner(text: str, settings: dict[str, Any] | None = None, *, kind: str = "own_update",
                 **meta: Any) -> dict[str, Any]:
    """Tell the owner something through the chosen Own-outcomes channel.

    WhatsApp goes to the owner's own number (relay, honours WhatsApp dry-run);
    voice uses the existing direct-TTS path; Telegram uses the existing sender and
    its toggle; ``log`` writes the audit trail only. A channel that can't deliver
    falls back to Telegram (when allowed) and then to the log, and says so.
    Every update lands in ``initiative_outcome_audit.jsonl`` with full text.
    """
    settings = load_settings() if settings is None else settings
    body = humanize(text, max_len=1500)
    from distr.core.initiative.outcome_delivery import already_delivered, outcome_key, record_delivered

    delivery_key = outcome_key(
        kind,
        meta.get("progress_kind") or "",
        meta.get("subject_id") or meta.get("ticket_id") or meta.get("run_id") or "",
        body,
    )
    text_key = outcome_key("delivered_text", body)
    notice_key = str(meta.get("notice_key") or "")
    if (
        already_delivered(delivery_key)
        or already_delivered(text_key)
        or (notice_key and already_delivered(f"notice:{notice_key}"))
    ):
        audit(kind, channel="log", chosen_channel=own_channel_choice(settings), delivered=False,
              fallback="already delivered", text=body, status="already_delivered", **meta)
        return {"channel": "log", "chosen_channel": own_channel_choice(settings), "delivered": False,
                "fallback": "already delivered", "text": body, "already_delivered": True}
    chosen = own_channel_choice(settings)
    channel, delivered, fallback = chosen, False, None
    fallback_channel = "telegram" if telegram_allowed(settings) else "log"
    if chosen == "whatsapp":
        jid = owner_whatsapp_jid(settings)
        if not jid:
            fallback, channel = "no WhatsApp number of your own is set", fallback_channel
        else:
            try:
                delivered = _whatsapp_to_owner(jid, body)
            except Exception:
                logger.warning("outcome_flow: owner WhatsApp update failed", exc_info=True)
                delivered = False
            if not delivered:
                fallback, channel = "WhatsApp didn't accept the update", fallback_channel
    elif chosen == "voice":
        spoken_text = _preview(body, 400)
        try:
            delivered = _speak(spoken_text)
        except Exception:
            logger.warning("outcome_flow: spoken update failed", exc_info=True)
            delivered = False
        if delivered and spoken_text:
            try:
                from distr.core.human_engagement import record_remote_reply_context

                record_remote_reply_context(
                    platform="desktop",
                    channel="voice",
                    outbound_text=spoken_text,
                    metadata={"kind": kind, **{k: v for k, v in meta.items() if isinstance(v, (str, int, float, bool))}},
                )
            except Exception:
                logger.debug("outcome_flow: could not record spoken reply context", exc_info=True)
        if not delivered:
            fallback, channel = "voice isn't available right now", fallback_channel
    if channel == "telegram" and not delivered:
        if telegram_allowed(settings):
            delivered = send_telegram(body, settings=settings)
            if not delivered:
                fallback, channel = (fallback or "Telegram didn't accept the update"), "log"
        else:
            fallback, channel = (fallback or "Telegram conversations are off"), "log"
    if channel == "log":
        delivered = True  # the audit record below is the delivery
    audit(kind, channel=channel, chosen_channel=chosen, delivered=delivered, fallback=fallback, text=body,
          status="delivered" if delivered else "not_delivered", **meta)
    if delivered:
        record_delivered(delivery_key)
        record_delivered(text_key)
        if notice_key:
            record_delivered(f"notice:{notice_key}")
    return {"channel": channel, "chosen_channel": chosen, "delivered": delivered, "fallback": fallback, "text": body}


def route_own_update(text: str, settings: dict[str, Any], *, kind: str = "initiative_update",
                     requires_response: bool = False, notice_key: str = "", **meta: Any) -> bool:
    """Own outcomes: send a proactive progress update through the chosen channel.

    Returns True when handled here. Telegram, questions that need an answer and
    other postures fall through (False) to the existing Telegram sender.
    """
    if requires_response or kind in _PROGRESS_SKIP_KINDS:
        return False
    if current_level(settings) != "own":
        return False
    if own_channel_choice(settings) == "telegram":
        audit("own_progress", channel="telegram", chosen_channel="telegram", delivered=None,
              text=humanize(text, max_len=1500), progress_kind=kind, status="handed_to_telegram_sender")
        return False
    notify_owner(text, settings, kind="own_progress", progress_kind=kind, notice_key=notice_key, **meta)
    return True


def announce_own_start(what: str, plan: str, settings: dict[str, Any] | None = None, **meta: Any) -> dict[str, Any]:
    """'I'm going to start this work; here's what I'm doing: …' via the chosen channel."""
    what = _preview(what or "a piece of work", 160).rstrip(".")
    plan = _preview(plan or "I'll take it from here and keep you posted.", 400)
    return notify_owner(f"I'm going to start this work: {what}. Here's what I'm doing: {plan}",
                        settings, kind="own_announce", **meta)


# ---------------------------------------------------------------------------
# Recommendations: a proactive observer across projects, inbox, calendar and memory
# ---------------------------------------------------------------------------

STUCK_DAYS = 5
RECOMMENDATION_REPEAT_DAYS = 3
_STOP = set(
    "the a an and or to of for in on with is are be it this that you your i my me we our at as by from "
    "have has was were will would about into what when where which their them they there these those".split()
)


def profile_hints(limit: int = 3) -> list[str]:
    """Short notes about the user from MemPalace. Empty when it's unavailable."""
    try:
        from distr.core.mempalace.adapter import get_adapter

        res = get_adapter().search(
            "who the user is: role, goals, priorities, preferences and working style", n_results=5, timeout=4
        ) or {}
    except Exception:
        logger.debug("outcome_flow: mempalace unavailable", exc_info=True)
        return []
    hits = res.get("results") or []
    if not hits and isinstance(res.get("documents"), list):
        hits = [{"content": d} for d in res["documents"]]
    out: list[str] = []
    for hit in hits:
        raw = (hit.get("content") or hit.get("text") or hit.get("document")) if isinstance(hit, dict) else hit
        clean = _preview(raw, 160)
        if clean and clean not in out:
            out.append(clean)
    return out[:limit]


def _keywords(texts: list[str]) -> set[str]:
    return {w for w in re.findall(r"[a-z]{4,}", " ".join(texts).lower()) if w not in _STOP}


def _rec(area: str, subject: str, text: str, *, project: str = "", pinned: bool = False,
         weight: int = 0, state: str = "") -> dict[str, Any]:
    fp = hashlib.sha256(f"{area}|{subject}|{state}".lower().encode()).hexdigest()[:16]
    return {"fp": fp, "area": area, "project": project, "pinned": pinned, "text": text, "weight": weight}


def _project_observations(now: datetime, max_projects: int = 8) -> tuple[list[str], list[dict[str, Any]], dict[str, int]]:
    """(done lines, recommendations, open counts by project name) from local boards."""
    from distr.core.db import get_session
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
    from distr.core.db.projects import Project

    ignored = ignored_project_ids()
    pinned = pinned_board_ids()
    since = now - timedelta(days=1)
    stuck_before = now - timedelta(days=STUCK_DAYS)
    done_words = ("done", "complete", "closed", "shipped", "released")
    done_lines: list[str] = []
    recs: list[dict[str, Any]] = []
    open_counts: dict[str, int] = {}
    with get_session() as db:
        projects = [p for p in db.query(Project).filter(Project.deleted_at.is_(None)).all() if int(p.id) not in ignored]

        def board_for(project):
            board_id = getattr(project, "kanban_board_id", None)
            board = db.get(KanbanBoard, int(board_id)) if board_id else None
            if board is None:
                board = db.query(KanbanBoard).filter(KanbanBoard.default_project_id == project.id).first()
            return board

        pairs = [(p, board_for(p)) for p in projects]
        pairs = [(p, b) for p, b in pairs if b is not None and not getattr(b, "archived", False)]
        pairs.sort(key=lambda pb: (0 if int(pb[1].id) in pinned else 1, getattr(pb[0], "position", 0) or 0))
        for project, board in pairs[:max_projects]:
            is_pinned = int(board.id) in pinned
            name = str(project.name or "a project")
            lanes = {l.id: (l.name or "") for l in db.query(KanbanLane).filter(KanbanLane.board_id == board.id).all()}
            tickets = db.query(KanbanTicket).filter(KanbanTicket.lane_id.in_(list(lanes) or [-1])).all()

            def lane(t):
                return lanes.get(t.lane_id, "").lower()

            done = [t for t in tickets if any(w in lane(t) for w in done_words)
                    and (getattr(t, "modified_date", None) or datetime.min) >= since]
            open_ = [t for t in tickets if not any(w in lane(t) for w in done_words) and "backlog" not in lane(t)]
            open_counts[name] = len(open_)
            if done:
                done_lines.append(f"{name}: " + "; ".join(_preview(t.title, 60) for t in done[:4]))
            stuck = sorted(
                [t for t in open_ if (getattr(t, "modified_date", None) or now) <= stuck_before],
                key=lambda t: getattr(t, "modified_date", None) or now,
            )
            for t in stuck[:2]:
                days = max(STUCK_DAYS, (now - t.modified_date).days)
                lane_name = lanes.get(t.lane_id, "its lane").strip() or "its lane"
                recs.append(_rec(
                    "stuck", f"{project.id}:{t.id}",
                    f"\u201c{_preview(t.title, 70)}\u201d in {name} hasn't moved from {lane_name} for {days} days. "
                    "Options: push it forward, hand it to an agent, or drop it so it stops weighing on the board.",
                    project=name, pinned=is_pinned, weight=3, state=f"{t.lane_id}:{days // 7}",
                ))
            if len(open_) >= 8:
                recs.append(_rec(
                    "load", str(project.id),
                    f"{name} has {len(open_)} open items. Picking the top three to finish this week would make the "
                    "rest easier to judge.",
                    project=name, pinned=is_pinned, weight=1, state=str(len(open_) // 5),
                ))
    return done_lines, recs, open_counts


def _inbox_observations(settings: dict[str, Any]) -> list[dict[str, Any]]:
    """Waiting work from the existing work scan (WhatsApp, email, Telegram, boards).

    The scan honours the per-source toggles and drops ignored projects; pinned first.
    """
    from distr.core.initiative.work_scanner import build_work_scan

    scan = build_work_scan(settings) or {}
    out = []
    for proposal in (scan.get("proposals") or [])[:6]:
        if not isinstance(proposal, dict):
            continue
        payload = proposal.get("payload") if isinstance(proposal.get("payload"), dict) else {}
        description = humanize(proposal.get("description") or "", max_len=200)
        if not description:
            continue
        src = source_label(normalize_source(payload.get("source") or proposal.get("action_type")))
        out.append(_rec(
            "waiting", f"{proposal.get('action_type')}|{description[:80]}",
            f"Waiting on you ({src}): {description}",
            pinned=bool(proposal.get("pinned")), weight=2,
        ))
    return out


def _calendar_observations(now: datetime, open_counts: dict[str, int]) -> list[dict[str, Any]]:
    """Meetings in the next day, linked to projects with open work. Needs Google connected."""
    from distr.core.agent.services.integrations.google_workspace import GoogleWorkspaceConnector

    connector = GoogleWorkspaceConnector()
    if not connector.is_connected():
        return []
    events = connector.get_calendar_events(time_min=now.astimezone(), time_max=(now + timedelta(days=1)).astimezone(),
                                           max_results=15) or []
    out = []
    for event in events:
        summary = str(event.get("summary") or "").strip()
        start = (event.get("start") or {}).get("dateTime") or (event.get("start") or {}).get("date") or ""
        when = start[11:16] if len(start) >= 16 else "tomorrow"
        for project, count in open_counts.items():
            if count and project and project.lower() in summary.lower():
                out.append(_rec(
                    "calendar", f"{summary}|{start[:10]}",
                    f"Before \u201c{_preview(summary, 60)}\u201d at {when}, {project} has {count} open "
                    f"item{'s' if count != 1 else ''}. A quick look first means you can decide in the room.",
                    project=project, weight=3,
                ))
                break
    if len(events) >= 5:
        out.append(_rec(
            "calendar", f"busy|{now.date().isoformat()}",
            f"The next day is busy: {len(events)} meetings. Worth protecting a block of focus time for what matters most.",
            weight=1,
        ))
    return out


_REPLY_HOLD_STATES = {"awaiting_decision", "held_for_approval", "blocked", "notification_failed"}


def _tension_observations(now: datetime) -> list[dict[str, Any]]:
    """Ignored project or client, but a client is still waiting: always surfaced, never silent."""
    from distr.core.initiative import attention

    out = []
    for item in attention.waiting_tensions(now=now):
        out.append(_rec("tension", f"{item['ticket_id']}|{item['reason']}", attention.tension_text(item),
                        project=item.get("project") or "", weight=6, state=f"{item['days'] // 3}"))
    return out


def _pending_reply_observations(now: datetime) -> list[dict[str, Any]]:
    """Client replies that are written and waiting on the owner (Telegram card, approval queue, blocked)."""
    out: list[dict[str, Any]] = []
    seen_tickets: set[str] = set()
    for key, flow in (_load_state().get("flows") or {}).items():
        if flow.get("kind") != "reply" or flow.get("status") not in _REPLY_HOLD_STATES:
            continue
        tid = str(flow.get("ticket_id"))
        if tid in seen_tickets:
            continue
        seen_tickets.add(tid)
        age_h = max(0, int((now.timestamp() - float(flow.get("created") or now.timestamp())) // 3600))
        status = flow.get("status")
        lead = ("is blocked and hasn't gone out" if status in {"blocked", "notification_failed"}
                else "is ready and waiting for your OK")
        out.append(_rec(
            "reply", f"flow|{key}",
            f"The update for {flow.get('client') or 'a client'} on {source_label(flow.get('source'))} {lead}"
            f"{f' ({age_h} h now)' if age_h >= 2 else ''}: \u201c{_preview(client_body(flow.get('body')), 120)}\u201d",
            weight=5 if status in {"blocked", "notification_failed"} else 4, state=f"{status}:{age_h // 12}",
        ))
    try:
        from distr.core.db import DevApprovalRequest, get_session

        with get_session() as db:
            rows = (db.query(DevApprovalRequest)
                    .filter(DevApprovalRequest.tool == "reply_delivery", DevApprovalRequest.status == "pending").all())
            for row in rows:
                try:
                    details = json.loads(row.details_json or "{}")
                except (TypeError, ValueError):
                    details = {}
                tid = str(details.get("ticket_id") or "")
                if tid and tid in seen_tickets:
                    continue
                seen_tickets.add(tid)
                out.append(_rec(
                    "reply", f"approval|{row.request_id}",
                    f"A reply on {source_label(details.get('channel'))} is waiting for your OK in the app: "
                    f"\u201c{_preview(client_body(details.get('body')), 120)}\u201d",
                    weight=4,
                ))
    except Exception:
        logger.debug("outcome_flow: pending reply approvals unavailable", exc_info=True)
    return out


def _link_observations(now: datetime, project_names: dict[int, str]) -> list[dict[str, Any]]:
    """Project links shape suggestions: linked Telegram groups and email that needs a project decision."""
    out: list[dict[str, Any]] = []
    from distr.core.incoming import project_links as pl
    from distr.core.initiative import attention

    links = pl.project_links(refresh=False) or []
    linked_groups: dict[str, set[int]] = {}
    empty_mail = 0
    for link in links:
        if not isinstance(link, dict):
            continue
        ids = {int(r["decisions_project_id"]) for r in link.get("projects") or []
               if isinstance(r, dict) and type(r.get("decisions_project_id")) is int}
        source = str(link.get("source") or "")
        if source == "telegram" and ids:
            linked_groups[str(link.get("source_thread_id"))] = ids
        if source in {"gmail", "mailshot"} and not ids:
            empty_mail += 1
    if linked_groups:
        try:
            from datetime import timezone

            from distr.core.db import TelegramGroupMessage, get_session

            since = now.astimezone(timezone.utc).replace(tzinfo=None) - timedelta(days=1)
            with get_session() as db:
                rows = (db.query(TelegramGroupMessage)
                        .filter(TelegramGroupMessage.created_date >= since).all())
            counts: dict[str, int] = {}
            titles: dict[str, str] = {}
            for row in rows:
                chat = str(row.chat_id or "")
                if chat in linked_groups:
                    counts[chat] = counts.get(chat, 0) + 1
                    titles[chat] = str(row.chat_title or row.chat_username or "the group")
            ignored = attention.ignored_project_ids()
            for chat, n in counts.items():
                for pid in sorted(linked_groups[chat]):
                    name = project_names.get(pid, "")
                    if not name or pid in ignored:
                        continue
                    out.append(_rec(
                        "linked", f"tg|{chat}|{pid}",
                        f"{n} new message{'s' if n != 1 else ''} in the {titles[chat]} Telegram group, which is linked to "
                        f"{name}. Worth a look before you decide what's next there.",
                        project=name, weight=2, state=str(n // 5),
                    ))
        except Exception:
            logger.debug("outcome_flow: linked Telegram group activity unavailable", exc_info=True)
    for key, entry in attention.address_links().items():
        ids = [int(p) for p in entry.get("project_ids") or []]
        if len(ids) > 1:
            names = " and ".join(project_names.get(p, f"project {p}") for p in ids)
            out.append(_rec(
                "linked", f"addr|{key}",
                f"Mail from {entry.get('address')} is linked to both {names}, so I won't guess which project new "
                "mail belongs to. Pick one, or tell me how to split it.", weight=3,
            ))
    for flag in attention.link_flags()[-6:]:
        ids = [int(p) for p in flag.get("project_ids") or []]
        names = " or ".join(project_names.get(p, f"project {p}") for p in ids) or "a project"
        subject = _preview(flag.get("subject") or "an email", 60)
        text = {
            "conflict": f"\u201c{subject}\u201d is linked to more than one project ({names}), so I haven't guessed where it "
                        "belongs. Tell me which one.",
            "topic_drift": f"The email thread now about \u201c{subject}\u201d has drifted from what it was linked for "
                           f"({names}). Still the right project?",
            "needs_link": f"\u201c{subject}\u201d arrived on a new thread that looks like your {names} conversation, but it "
                          "isn't linked, so it was left out of triage. Link it?",
        }.get(str(flag.get("kind")))
        if text:
            out.append(_rec("linked", f"flag|{flag.get('kind')}|{flag.get('source')}|{flag.get('thread')}", text,
                            weight=3 if flag.get("kind") != "topic_drift" else 2))
    if empty_mail:
        out.append(_rec(
            "linked", "mail-empty",
            f"{empty_mail} email conversation{'s are' if empty_mail != 1 else ' is'} linked without a project, so new mail "
            "there is left out of triage. Link the sender's address to a project and future mail will route on its own.",
            weight=1, state=str(empty_mail),
        ))
    return out


def _automation_observations(now: datetime, project_names: dict[int, str]) -> list[dict[str, Any]]:
    """Automations that need a decision: overdue, or still scheduled on a set-aside project."""
    from distr.core.automation.store import list_automations
    from distr.core.initiative import attention

    ignored = attention.ignored_project_ids()
    out: list[dict[str, Any]] = []
    for auto in list_automations() or []:
        if str(auto.get("status") or "active").lower() != "active":
            continue
        name = str(auto.get("name") or "An automation")
        pid = auto.get("linked_project_id")
        pname = project_names.get(int(pid), "") if pid is not None else ""
        if pid is not None and int(pid) in ignored:
            out.append(_rec(
                "automation", f"auto-ignored|{auto.get('id')}",
                f"\u201c{_preview(name, 60)}\u201d is still set to run for {pname or 'a project'} you set aside. "
                "I'll hold its automatic runs; run it yourself, pause it, or tell me to keep it going.",
                project=pname, weight=3,
            ))
            continue
        nxt = str(auto.get("next_run_at") or "")
        try:
            due = datetime.fromisoformat(nxt.replace("Z", "+00:00")) if nxt else None
        except ValueError:
            due = None
        if due is not None and now.astimezone() - due.astimezone() > timedelta(days=1):
            out.append(_rec(
                "automation", f"auto-overdue|{auto.get('id')}",
                f"\u201c{_preview(name, 60)}\u201d was due {due.astimezone().strftime('%a %d %b %H:%M')} and hasn't run. "
                "Run it now, fix its schedule, or pause it.", project=pname, weight=2, state=nxt[:10],
            ))
    return out


def attention_hints(limit: int = 4) -> list[str]:
    """What the memory palace says about what matters and what to set aside (separate from who the user is)."""
    try:
        from distr.core.mempalace.adapter import get_adapter

        res = get_adapter().search(
            "which projects and clients matter most right now, and which to ignore, pause or not worry about",
            n_results=6, timeout=4,
        ) or {}
    except Exception:
        return []
    hits = res.get("results") or []
    if not hits and isinstance(res.get("documents"), list):
        hits = [{"content": d} for d in res["documents"]]
    out: list[str] = []
    for hit in hits:
        raw = (hit.get("content") or hit.get("text") or hit.get("document")) if isinstance(hit, dict) else hit
        clean = _preview(raw, 220)
        if clean and clean not in out:
            out.append(clean)
    return out[:limit]


def _project_name_map() -> dict[int, str]:
    try:
        from distr.core.db import get_session
        from distr.core.db.projects import Project

        with get_session() as db:
            return {int(p.id): str(p.name or "") for p in db.query(Project).filter(Project.deleted_at.is_(None)).all()}
    except Exception:
        return {}



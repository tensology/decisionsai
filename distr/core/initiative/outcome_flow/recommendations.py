"""Recommendation building, digests, and proactive delivery."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger("distr.core.initiative.outcome_flow")


def build_recommendations(settings: dict[str, Any] | None = None, *, now: datetime | None = None) -> dict[str, Any]:
    """Gather done work, outstanding actions and suggestions. Every source is optional.

    Sources: boards, the work scan, calendar, client replies waiting on the owner, project links
    (Telegram groups, email address links), automations, and ignored-but-waiting clients.
    The memory palace and the durable attention store decide what is boosted and what is
    quieted; a waiting client is never quieted.
    """
    settings = load_settings() if settings is None else settings
    now = now or datetime.now()
    done_lines: list[str] = []
    recs: list[dict[str, Any]] = []
    open_counts: dict[str, int] = {}
    sources: dict[str, str] = {}
    try:
        done_lines, project_recs, open_counts = _project_observations(now)
        recs += project_recs
        sources["projects"] = "ok"
    except Exception:
        logger.warning("outcome_flow: project observations failed", exc_info=True)
        sources["projects"] = "unavailable"
    try:
        recs += _inbox_observations(settings)
        sources["inbox"] = "ok"
    except Exception:
        logger.warning("outcome_flow: work scan for recommendations failed", exc_info=True)
        sources["inbox"] = "unavailable"
    try:
        recs += _calendar_observations(now, open_counts)
        sources["calendar"] = "ok"
    except Exception:
        logger.debug("outcome_flow: calendar observations unavailable", exc_info=True)
        sources["calendar"] = "unavailable"
    names = _project_name_map()
    for label, fn in (("tensions", lambda: _tension_observations(now)),
                      ("pending_replies", lambda: _pending_reply_observations(now)),
                      ("links", lambda: _link_observations(now, names)),
                      ("automations", lambda: _automation_observations(now, names))):
        try:
            recs += fn()
            sources[label] = "ok"
        except Exception:
            logger.debug("outcome_flow: %s observations unavailable", label, exc_info=True)
            sources[label] = "unavailable"
    profile = profile_hints()
    sources["memory"] = "ok" if profile else "empty"
    hints = attention_hints() if profile or sources["memory"] == "ok" else []
    try:
        from distr.core.initiative import attention

        clients = [c.get("label") for c in attention.ignored_clients() if c.get("label")]
        steer = attention.attention_profile([*profile, *hints], names.values(), clients)
    except Exception:
        steer = {"boost": {}, "quiet": set(), "reasons": {}}
    focus = _keywords(profile)
    kept: list[dict[str, Any]] = []
    quieted: list[str] = []
    for rec in recs:
        project = rec.get("project") or ""
        if project in steer["quiet"] and rec["area"] in {"stuck", "load", "calendar", "linked", "automation"}:
            quieted.append(project)  # routine items for a project memory says to set aside
            continue
        rec["relevance"] = len(focus & _keywords([rec["text"], project])) + int(steer["boost"].get(project, 0))
        if project in steer["boost"]:
            rec["focus_reason"] = steer["reasons"].get(project, "")
        kept.append(rec)
    recs = kept
    recs.sort(key=lambda r: (0 if r["area"] == "tension" else 1, 0 if r.get("pinned") else 1,
                             -r.get("relevance", 0), -r.get("weight", 0)))
    return {"done": done_lines, "recommendations": recs, "profile": profile, "sources": sources,
            "focus": sorted(steer["boost"], key=lambda n: -steer["boost"][n]), "quieted": sorted(set(quieted)),
            "focus_reasons": steer["reasons"]}


def recommendations_digest(settings: dict[str, Any] | None = None, *, now: datetime | None = None,
                           dedupe: bool = False, record: bool = False, max_items: int = 8) -> str | None:
    """Humanized round-up. With ``dedupe`` items sent in the last few days are left out;
    returns None when there's nothing new to say."""
    now = now or datetime.now()
    data = build_recommendations(settings, now=now)
    recs = data["recommendations"]
    seen: dict[str, str] = {}
    if dedupe or record:
        seen = dict(_load_state().get("recommendations_seen") or {})
    if dedupe:
        cutoff = (now - timedelta(days=RECOMMENDATION_REPEAT_DAYS)).date().isoformat()
        recs = [r for r in recs if seen.get(r["fp"], "") < cutoff]
    recs = recs[:max_items]
    if dedupe and not recs:
        return None
    if record and recs:
        with _LOCK:
            state = _load_state()
            seen = dict(state.get("recommendations_seen") or {})
            for r in recs:
                seen[r["fp"]] = now.date().isoformat()
            keep_after = (now - timedelta(days=30)).date().isoformat()
            state["recommendations_seen"] = {k: v for k, v in seen.items() if v >= keep_after}
            _save_state(state)
    if not recs and not data["done"]:
        return "Quiet on all fronts: nothing finished recently and nothing that needs a decision from you."
    intro = "Here's what I'd put in front of you so you can decide what happens next"
    intro += ", with your priorities in mind:" if data["profile"] else ":"
    parts = [intro]
    tensions = [r for r in recs if r["area"] == "tension"]
    replies = [r for r in recs if r["area"] == "reply"]
    decide = [r for r in recs if r["area"] in {"stuck", "load", "calendar", "linked", "automation"}]
    waiting = [r for r in recs if r["area"] == "waiting"]
    if tensions:
        parts.append("Still waiting, even though you set them aside\n" + "\n".join(f"- {r['text']}" for r in tensions))
    if replies:
        parts.append("Replies waiting on you\n" + "\n".join(f"- {r['text']}" for r in replies))
    if data.get("focus") or data.get("quieted"):
        bits = []
        if data.get("focus"):
            bits.append("Keeping " + ", ".join(data["focus"][:3]) + " up front")
        if data.get("quieted"):
            bits.append("leaving routine items for " + ", ".join(data["quieted"][:3]) + " out, as you asked")
        parts.append("; ".join(bits) + ".")
    if decide:
        parts.append("Worth a decision\n" + "\n".join(
            f"{i}. {r['text']}{' (pinned)' if r.get('pinned') else ''}" for i, r in enumerate(decide, 1)))
    if waiting:
        parts.append("Waiting on you\n" + "\n".join(f"- {r['text']}" for r in waiting))
    if data["done"]:
        parts.append("Done lately\n" + "\n".join(f"- {line}" for line in data["done"][:6]))
    parts.append("Tell me which of these you'd like me to take on, or say \u201cproposals\u201d to see what's come in.")
    return humanize("\n\n".join(parts), max_len=3500)


def project_report(settings: dict[str, Any] | None = None, *, max_projects: int = 8) -> str:
    """On-demand round-up (no de-duplication): what's done, what's open, what to decide."""
    return recommendations_digest(settings) or "Nothing new to flag right now."


# ---------------------------------------------------------------------------
# "Be my assistant": gentle in-day suggestions (setting key: initiative_recommendations)
# ---------------------------------------------------------------------------
# Same engine as above (build_recommendations + MemPalace re-ranking). What changed
# is delivery: there is no fixed clock. The Initiative tick (every 60 s) calls
# maybe_send_recommendations(); it only re-reads the engine after observed
# activity (a ticket changed on a board) or a slow refresh (new mail, chat,
# Telegram, Jira or calendar can arrive without board activity), holds back while
# a calendar event is running, paces itself, and offers at most a couple of items
# at a time. Each nudge goes to exactly one place, set by the same-channel rule in
# ``initiative.channel_select`` (12 Nov 2026): a reply goes back on the channel the
# incoming message came from; a proactive suggestion has no incoming message, so it
# stays in the in-app list (Settings > Initiative, "From your assistant"). Nothing
# scores activity or picks a "best" channel, and nothing asks where to send it.
# WhatsApp is never used from this path.

ASSISTANT_EVAL_MIN_S = 5 * 60       # earliest re-read after observed activity
ASSISTANT_REFRESH_S = 90 * 60       # re-read anyway so incoming items and calendar are noticed
ASSISTANT_NUDGE_GAP_S = 45 * 60     # never two nudges closer than this
ASSISTANT_MAX_PER_DAY = 6
ASSISTANT_ITEMS_PER_NUDGE = 2
ASSISTANT_NUDGE_TTL_S = 12 * 3600   # unanswered suggestions quietly fade
ASSISTANT_ACTIVE_WINDOW = timedelta(hours=2)
ASSISTANT_KEEP = 30


def _activity_marker(now: datetime) -> tuple[str, set[str]]:
    """What the user is doing in projects: latest board change + projects touched recently."""
    from sqlalchemy import func

    from distr.core.db import get_session
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
    from distr.core.db.projects import Project

    from datetime import timezone

    # Board timestamps are stored as naive UTC.
    since = now.astimezone(timezone.utc).replace(tzinfo=None) - ASSISTANT_ACTIVE_WINDOW
    with get_session() as db:
        latest = db.query(func.max(KanbanTicket.modified_date)).scalar()
        board_ids = {
            int(b) for (b,) in db.query(KanbanLane.board_id)
            .join(KanbanTicket, KanbanTicket.lane_id == KanbanLane.id)
            .filter(KanbanTicket.modified_date >= since).distinct().all() if b is not None
        }
        active: set[str] = set()
        if board_ids:
            ignored = ignored_project_ids()
            for project in db.query(Project).filter(Project.deleted_at.is_(None)).all():
                if int(project.id) in ignored:
                    continue
                board_id = getattr(project, "kanban_board_id", None)
                if board_id and int(board_id) in board_ids:
                    active.add(str(project.name or ""))
            for board in db.query(KanbanBoard).filter(KanbanBoard.id.in_(list(board_ids))).all():
                pid = getattr(board, "default_project_id", None)
                if pid and int(pid) not in ignored:
                    project = db.get(Project, int(pid))
                    if project is not None and getattr(project, "deleted_at", None) is None:
                        active.add(str(project.name or ""))
    active.discard("")
    return (str(latest or ""), active)


def _in_meeting_now(now: datetime) -> bool:
    """True while a timed calendar event is running (don't break flow). False if unknown."""
    try:
        from distr.core.agent.services.integrations.google_workspace import GoogleWorkspaceConnector

        connector = GoogleWorkspaceConnector()
        if not connector.is_connected():
            return False
        events = connector.get_calendar_events(time_min=now.astimezone(),
                                               time_max=(now + timedelta(minutes=1)).astimezone(),
                                               max_results=5) or []
    except Exception:
        logger.debug("outcome_flow: meeting check unavailable", exc_info=True)
        return False
    for event in events:
        start = (event.get("start") or {}).get("dateTime")
        end = (event.get("end") or {}).get("dateTime")
        if not start or not end:
            continue  # all-day items aren't meetings
        try:
            if datetime.fromisoformat(start) <= now.astimezone() < datetime.fromisoformat(end):
                return True
        except ValueError:
            continue
    return False


def assistant_nudges(*, now: datetime | None = None) -> list[dict[str, Any]]:
    """Open in-app suggestions, newest first (not dismissed, not faded)."""
    ts = (now or datetime.now()).timestamp()
    items = (_load_state().get("assistant") or {}).get("nudges") or []
    # Only what was placed in the app: suggestions sent to Telegram or spoken, or waiting
    # for an answer about where they should go, are not shown here a second time.
    # Suggestions the same channel couldn't take are shown too, marked undelivered:
    # they are never re-sent on a different channel.
    live = [n for n in items if not n.get("dismissed") and not n.get("held_for")
            and ((n.get("channel") or "in_app") == "in_app" or n.get("undelivered"))
            and ts - float(n.get("created_ts") or 0) < ASSISTANT_NUDGE_TTL_S]
    return sorted(live, key=lambda n: -float(n.get("created_ts") or 0))


def dismiss_assistant_nudge(nudge_id: str) -> bool:
    with _LOCK:
        state = _load_state()
        a = dict(state.get("assistant") or {})
        nudges = list(a.get("nudges") or [])
        hit = False
        for n in nudges:
            if n.get("id") == nudge_id and not n.get("dismissed"):
                n["dismissed"] = True
                hit = True
        if hit:
            a["nudges"] = nudges
            state["assistant"] = a
            _save_state(state)
    if hit:
        try:
            from distr.core.initiative.channel_select import record_dismissed

            record_dismissed("in_app")
        except Exception:
            logger.debug("outcome_flow: dismissal not recorded for channel choice", exc_info=True)
    return hit


def maybe_send_recommendations(settings: dict[str, Any], *, now: datetime | None = None) -> bool:
    """"Be my assistant" (Standard / Own, setting on). Quiet is always off.

    Offers a gentle in-app suggestion when observed activity warrants one; no fixed
    daily run. Returns True when a nudge was offered. Name kept for the service tick.
    """
    level = current_level(settings)
    if level not in {"operate", "own"}:
        return False
    if not _flag(settings, "initiative_recommendations", False):
        return False
    now = now or datetime.now()
    ts = now.timestamp()
    today = now.date().isoformat()
    a = dict(_load_state().get("assistant") or {})
    if ts - float(a.get("last_nudge") or 0) < ASSISTANT_NUDGE_GAP_S:
        return False
    if a.get("day") == today and int(a.get("day_count") or 0) >= ASSISTANT_MAX_PER_DAY:
        return False
    try:
        marker, active = _activity_marker(now)
    except Exception:
        logger.debug("outcome_flow: activity marker unavailable", exc_info=True)
        marker, active = "", set()
    since_eval = ts - float(a.get("last_eval") or 0)
    observed = marker != a.get("marker")
    if not ((observed and since_eval >= ASSISTANT_EVAL_MIN_S) or since_eval >= ASSISTANT_REFRESH_S):
        return False
    if _in_meeting_now(now):
        with _LOCK:
            state = _load_state()
            cur = dict(state.get("assistant") or {})
            cur["last_eval"] = ts
            state["assistant"] = cur
            _save_state(state)
        return False
    from distr.core.initiative import channel_select

    try:
        if channel_select.waiting_for_answer(now):
            return False  # asked where suggestions like this should go; wait for the answer
    except Exception:
        logger.debug("outcome_flow: channel question state unavailable", exc_info=True)
    data = build_recommendations(settings, now=now)
    with _LOCK:
        state = _load_state()
        cur = dict(state.get("assistant") or {})
        seen = dict(state.get("recommendations_seen") or {})
        cutoff = (now - timedelta(days=RECOMMENDATION_REPEAT_DAYS)).date().isoformat()
        fresh = [r for r in data["recommendations"] if seen.get(r["fp"], "") < cutoff]
        # Timed around the user's activity: projects they touched recently come first.
        # A client waiting behind an ignore always comes first, then held replies.
        fresh.sort(key=lambda r: (0 if r["area"] == "tension" else 1 if r["area"] == "reply" else 2,
                                  0 if r.get("project") and r["project"] in active else 1))
        picks = fresh[:ASSISTANT_ITEMS_PER_NUDGE]
        cur["last_eval"] = ts
        cur["marker"] = marker
        new_nudges: list[dict[str, Any]] = []
        if picks:
            for r in picks:
                seen[r["fp"]] = today
                why = ("Someone is waiting even though you set this aside" if r["area"] == "tension"
                       else f"You've been working in {r['project']}" if r.get("project") in active
                       else f"You said {r['project']} matters" if r.get("focus_reason")
                       else "New since I last looked")
                new_nudges.append({
                    "id": f"{r['fp']}-{int(ts)}", "fp": r["fp"], "area": r["area"],
                    "project": r.get("project") or "", "pinned": bool(r.get("pinned")),
                    "text": humanize(r["text"], max_len=300), "why": why,
                    "created": now.astimezone().isoformat(timespec="minutes"), "created_ts": ts,
                })
            cur["last_nudge"] = ts
            cur["day_count"] = (int(cur.get("day_count") or 0) if cur.get("day") == today else 0) + 1
            cur["day"] = today
            keep_after = (now - timedelta(days=30)).date().isoformat()
            state["recommendations_seen"] = {k: v for k, v in seen.items() if v >= keep_after}
        state["assistant"] = cur
        _save_state(state)
    if not picks:
        return False
    # Same-channel rule: a proactive suggestion has no incoming message, so it stays in the app.
    try:
        choice = channel_select.decide(now=now, incoming=None)
    except Exception:
        logger.warning("outcome_flow: channel choice unavailable; keeping the suggestion in the app", exc_info=True)
        choice = channel_select.Choice("in_app", 0.0, False, None, ["channel choice unavailable"])
    channel_select.place(new_nudges, choice, settings, now=now, level=level,
                         meta={"active_projects": sorted(active), "sources": data.get("sources")})
    return True


# ---------------------------------------------------------------------------
# Telegram entry point (private chat)
# ---------------------------------------------------------------------------

_CALLBACK_RE = re.compile(r"^(oc|ip|pw):([A-Za-z0-9]+):([a-z_]+)$")
_ASK_CALLBACK_RE = re.compile(r"^ac:([0-9a-f]{12}):(in_app|telegram|spoken)$")



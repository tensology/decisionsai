"""Incoming proposals — the first thing in the Incoming workspace.

Modelled on Tensology's ``IncomingWorkProposal`` pipeline (see
``www.tensology.com/backend/webapp/apps/main/incoming_triage.py``):

    connected conversation  ->  triage  ->  proposal (title, tasks, project, estimate)

Two rules shape this module:

1. **Built from the connected channels, not the site.** Proposals are derived from
   the same WhatsApp / Telegram / Gmail / Mailshot messages the Incoming workspace
   already shows, so Decisions does not depend on Tensology to have proposals.
2. **Reconciled with Tensology, never duplicated.** Tensology is the canonical
   record while both run side by side. A proposal that already exists on Tensology
   (same channel + thread) is shown once, from Tensology, and the local candidate
   for that thread is suppressed.

Channel stores stay read-only. Successful handoffs are recorded on Development threads.
"""

from __future__ import annotations

import json
import logging
import hashlib
import re
import threading
import time
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Any
from distr.core.incoming.expiry import ACTIVE_STATUSES, proposal_expiry, proposal_source_started_at, proposal_source_order_key, source_instant
from distr.core.incoming.telegram_topics import split_telegram_source

# A local candidate must be *work*: an explicit request or a reported problem.
# Matches Tensology's "is_actionable" intent; the LLM triage phase makes it exact.
_REQUEST_RE = re.compile(
    r"\?|please|can you|could you|would you|need(?:s|ed)?\b|require|fix|broken|"
    r"\berror\b|\bbug\b|not working|doesn'?t work|investigate|quote|proposal|invoice|"
    r"payment|deadline|urgent|asap|wrong|incorrect|missing|reverify|expire|failed|"
    r"outage|\bdown\b|follow up|chase|refund|reconnect|push\b",
    re.I,
)
# Newsletters, bots and digests are never client work.
_NOISE_RE = re.compile(
    r"no-?reply|donotreply|newsletter|digest|daily\.dev|informer@|notification|"
    r"marketing|mailer|automated",
    re.I,
)
# Our own messages (the owner), and simulated test traffic.
_SELF_RE = re.compile(r"(^|\W)(?:owner|demoowner)(\W|$)", re.I)
_TEST_RE = re.compile(r"\bsimulated\b|fake jid", re.I)
# A conversation that only ends in "thanks"/"ok" has no work left in it.
_ACK_RE = re.compile(
    r"^\W*(?:thanks?(?: you)?|thankyou|appreciate[ds]?|ok(?:ay)?|sure|great|perfect|"
    r"regards|cheers|noted|will do|see you|sounds good|as long as|take (?:all )?the time|"
    r"no worries|got it|understood|i understand|awesome|nice|cool|morning team)\b",
    re.I,
)
_ACK_EMOJI_RE = re.compile(r"^[\s👍👌🙏✅❤\ufe0f\U0001f3fb-\U0001f3ff.!]+$")
_CHANNELS = {"whatsapp", "gmail", "mailshot", "telegram"}
_PRIORITY_ALIASES = {
    "normal": "medium",
    "default": "medium",
    "moderate": "medium",
    "standard": "medium",
    "critical": "high",
    "asap": "urgent",
    "immediate": "urgent",
    "emergency": "urgent",
    "lowest": "low",
    "highest": "urgent",
}
_VALID_PRIORITIES = {"low", "medium", "high", "urgent"}


def normalize_priority(value):
    """Map model/provider priority words onto the canonical proposal scale."""
    key = str(value or "").strip().lower()
    key = _PRIORITY_ALIASES.get(key, key)
    return key if key in _VALID_PRIORITIES else "medium"


def _parse_iso(text: Any) -> datetime | None:
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _latest_activity(row: dict[str, Any]) -> datetime | None:
    for key in ("created_at", "updated_at", "last_activity"):
        at = _parse_iso(row.get(key))
        if at:
            return at
    times = [
        at
        for ev in (row.get("evidence") or [])
        if isinstance(ev, dict) and (at := _parse_iso(ev.get("sent_at")))
    ]
    return max(times) if times else None


def _project_map() -> dict[str, int]:
    """Decisions projects by lowercased name, for mapping a Tensology project onto a local one."""
    from distr.core.db import get_session
    from distr.core.db.projects import Project

    with get_session() as session:
        return {str(row.name).strip().lower(): int(row.id) for row in session.query(Project).filter(Project.deleted_at.is_(None)).all()
                if not getattr(row, "agent_ignored", False)}



def _normalize_task_item(item: Any) -> Any:
    """Keep rich FRAC task objects when present; otherwise a clean title string."""
    if isinstance(item, dict):
        title = str(
            item.get("title")
            or item.get("name")
            or item.get("task")
            or item.get("summary")
            or ""
        ).strip()
        description = str(
            item.get("description")
            or item.get("details")
            or item.get("detail")
            or item.get("body")
            or ""
        ).strip()
        acceptance = item.get("acceptance_criteria") or item.get("acceptance") or item.get("done_when") or item.get("criteria") or ""
        if isinstance(acceptance, list):
            acceptance_text = "\n".join(str(row).strip() for row in acceptance if str(row).strip())
        else:
            acceptance_text = str(acceptance or "").strip()
        status = str(item.get("status") or item.get("state") or "").strip()
        estimate = item.get("estimate", item.get("estimated_minutes", item.get("minutes")))
        if not (title or description or acceptance_text or status):
            return ""
        out: dict[str, Any] = {"title": title or description[:120] or "Task"}
        if description:
            out["description"] = description
        if acceptance_text:
            out["acceptance_criteria"] = acceptance_text
        if status:
            out["status"] = status
        if estimate not in (None, ""):
            out["estimate"] = estimate
        return out
    return str(item).strip()


def _normalize_tasks(values: Any) -> list[Any]:
    if not isinstance(values, list):
        return []
    out: list[Any] = []
    for item in values:
        normalized = _normalize_task_item(item)
        if normalized:
            out.append(normalized)
    return out[:50]

def merge_retry_reference(value: Any) -> dict | None:
    if not isinstance(value, dict):
        return None
    replacement = value.get('replacement_id')
    originals = value.get('original_ids')
    if (type(replacement) is not int or replacement <= 0 or not isinstance(originals, list) or len(originals) != 2
            or any(type(item) is not int or item <= 0 or item == replacement for item in originals)
            or originals[0] == originals[1]):
        return None
    return {'replacement_id': replacement, 'original_ids': sorted(originals)}


def _decisions_approval_ticket(tensology_id: Any) -> int | None:
    """The Pi write proposal ticket this Incoming row mirrors, if it is approval-managed in Decisions."""
    try:
        wanted = int(tensology_id)
    except (TypeError, ValueError):
        return None
    try:
        from distr.core.initiative import pi_write_proposals as pw

        for key, rec in (pw._load() or {}).items():
            if isinstance(rec, dict) and rec.get("tensology_id") == wanted:
                try:
                    return int(key)
                except (TypeError, ValueError):
                    return None
    except Exception:
        return None
    return None


def require_startable(proposal: dict[str, Any], *, verb: str) -> None:
    """Keep Decisions code-change requests on their Initiative approval path.

    Incoming expiry is informational. Initiative enforces staleness at the approval key,
    which is the only dispatcher for its code-change requests.
    """
    ticket = proposal.get("approval_ticket_id") or _decisions_approval_ticket(_tensology_id(proposal.get("id")))
    if ticket is not None:
        raise ValueError(
            f"This proposal is a Decisions code-change request (ticket {ticket}). Approve it in Decisions; "
            f"Incoming will not {verb} it.")


def _from_tensology(row: dict[str, Any], project_map: dict[str, int] | None = None) -> dict[str, Any] | None:
    """Map a Tensology work-request onto the Incoming proposal shape.

    The Tensology project name is resolved to a Decisions project so Create Thread and the
    project label use the local project, while the Tensology name is kept for display when
    no local project matches yet.
    """
    if not isinstance(row, dict) or row.get("id") in (None, ""):
        return None
    conversation = row.get("source_conversation") if isinstance(row.get("source_conversation"), dict) else {}
    project = row.get("project") if isinstance(row.get("project"), dict) else {}
    source = str(row.get("source") or "tensology").strip().lower() or "tensology"
    thread_id = str(conversation.get("thread_id") or "").strip()
    at = _latest_activity(row)
    tensology_project_name = str(project.get("name") or "").strip()
    local_project_id = project.get("decisions_project_id") or (project_map or {}).get(tensology_project_name.lower())
    source_started = proposal_source_started_at(row)
    approval_ticket = _decisions_approval_ticket(row.get("id"))
    context_ids = {str(value) for value in row.get('source_context_message_ids') or []}
    message_ids = [str(value) for value in row.get('source_message_ids') or [] if value]
    if not message_ids:
        message_ids = [
            str(ev['id']) for ev in row.get('evidence') or [] if isinstance(ev, dict) and ev.get('id')
            and (source != 'whatsapp' or (not ev.get('context_only') and str(ev['id']) not in context_ids))
        ]
    return {
        "id": f"tensology:{row.get('id')}",
        "origin": "tensology",
        "dedupe_key": f"{source}:{thread_id}" if thread_id else f"tensology:{row.get('id')}",
        "title": str(row.get("title") or "").strip(),
        "description": str(row.get("description") or "").strip(),
        "tasks": _normalize_tasks(row.get("source_task_details") or row.get("tasks")),
        "priority": normalize_priority(row.get("priority")),
        "updated_at": row.get("updated_at"),
        "details_edited_at": row.get("details_edited_at"),
        "merge_revision": row.get("merge_revision"),
        "merge_source_reserved": row.get("merge_source_reserved") is True,
        "merge_retry": merge_retry_reference(row.get("merge_retry")),
        "requires_merge_receipt": row.get("requires_merge_receipt") is True,
        "source_identity": row.get("source_identity"),
        "task_completed_indexes": row.get("task_completed_indexes") or [],
        "estimated_minutes": row.get("estimated_minutes"),
        "estimated_amount": row.get("estimated_amount"),
        "confidence": row.get("confidence"),
        "rationale": str(row.get("rationale") or "").strip(),
        "project_id": local_project_id,
        "needs_project": row.get('needs_project') is True and project.get('id') is None,
        "candidate_projects": [{'id': p['decisions_project_id'], 'name': p['name']}
                               for p in row.get('candidate_projects') or [] if type(p.get('decisions_project_id')) is int],
        "project_name": tensology_project_name,
        "tensology_project_id": project.get("id"),
        "tensology_project_name": tensology_project_name,
        "source": source,
        "source_label": source.title(),
        "source_thread_id": thread_id,
        "participant": str(row.get("participant") or conversation.get("participant_name") or ""),
        "status": str(row.get("status") or "pending"),
        "created_at": at.isoformat() if at else "",
        "message_ids": message_ids,
        "source_context_message_ids": [str(value) for value in row.get('source_context_message_ids') or []],
        "stored_status": str(row.get('stored_status') or row.get('status') or 'pending'),
        "source_started_at": source_started.isoformat() if source_started else None,
        "evidence": [
            {
                "id": str(ev.get("id") or ""),
                "body": str(ev.get("body") or ""),
                "sent_at": str(ev.get("sent_at") or ""),
                "sender_name": str(ev.get("sender_name") or ""),
                "sender_address": str(ev.get("sender_address") or ""),
                "direction": str(ev.get("direction") or ""),
                **({"original_source": dict(ev['original_source'])} if isinstance(ev.get('original_source'), dict) else {}),
                **({key: str(ev[key]) for key in ('transcript', 'caption', 'media_type') if ev.get(key)}),
                **({'context_only': True} if ev.get('context_only') or ev in (row.get('context_evidence') or []) else {}),
            }
            for ev in (row.get("evidence") or []) + (row.get('context_evidence') or [])
            if isinstance(ev, dict)
        ],
        "attachments": [
            {
                "name": str(a.get("name") or "attachment"),
                "mime_type": str(a.get("mime_type") or a.get("type") or ""),
                "kind": str(a.get("kind") or ""),
                "caption": str(a.get("caption") or ""),
                "transcript": str(a.get("transcript") or ""),
                "api_path": str(a.get("api_path") or ""),
                "source_message_id": str(a.get("source_message_id") or ""),
                "size": a.get("size") or 0,
                "sha256": str(a.get("sha256") or ""),
            }
            for a in (row.get("attachments") or [])
            if isinstance(a, dict)
        ],
        "tickets": row.get("tickets") or [],
        "followup_work_request_id": row.get('followup_work_request_id'),
        "related_ticket_id": row.get('related_ticket_id'),
        "followup": row.get('followup') if isinstance(row.get('followup'), dict) else None,
        "source_conversation": conversation,
        **({'source_scope': [dict(ref) for ref in row['source_scope'] if isinstance(ref, dict)]}
           if isinstance(row.get('source_scope'), list) else {}),
        "decisions_project_id": row.get("decisions_project_id"),
        "can_push_to_thread": bool(local_project_id),
        "approval_managed": approval_ticket is not None,
        "approval_ticket_id": approval_ticket,
    }


def fetch_attachment(api_path: str) -> tuple[bytes, str]:
    """Fetch one Tensology attachment with the API key kept server-side.

    Downloads once into Decisions managed storage (no hot-link on every preview).
    Only work-request and ticket attachment paths are allowed.
    """
    from distr.core.incoming.media import cached_tensology_attachment_bytes

    return cached_tensology_attachment_bytes(api_path)


# ---------------------------------------------------------------- LLM triage
#
# Mirrors Tensology's incoming_triage.py: a conversation is grouped, sent to the
# model with candidate projects, and the model returns the proposal fields. This
# is what makes a local proposal look exactly like a Tensology one.

_TRIAGE_CACHE: dict[str, Any] = {"at": 0.0, "proposals": [], "running": False}
_AUTO_ACCEPT_LOCK = threading.Lock()

# One in-process cache for the Incoming proposals list. Event-driven only:
# serve the last built payload until dismiss / thread creation / WS decision /
# new proposal / explicit Resync invalidates it. No TTL layers.
_PROPOSALS_LIST_CACHE: dict[str, Any] = {"payload": None}
_PROPOSALS_LIST_LOCK = threading.Lock()
_ANY_PROPOSAL_AUTHORITY = object()


def invalidate_proposals_list_cache() -> None:
    """Drop the cached Incoming list so the next read rebuilds from sources."""
    with _PROPOSALS_LIST_LOCK:
        _PROPOSALS_LIST_CACHE["payload"] = None


def _clone_proposals_list_payload(payload: dict[str, Any]) -> dict[str, Any]:
    import copy
    return copy.deepcopy(payload)


def _store_proposals_list_cache(payload: dict[str, Any], *, authority=None) -> dict[str, Any]:
    stored = _clone_proposals_list_payload(payload)
    with _PROPOSALS_LIST_LOCK:
        _PROPOSALS_LIST_CACHE["payload"] = stored
        _PROPOSALS_LIST_CACHE["authority"] = authority
    return _clone_proposals_list_payload(stored)


def _cached_proposals_list(*, authority=_ANY_PROPOSAL_AUTHORITY) -> dict[str, Any] | None:
    with _PROPOSALS_LIST_LOCK:
        payload = _PROPOSALS_LIST_CACHE.get("payload")
        if payload is None:
            return None
        if authority is not _ANY_PROPOSAL_AUTHORITY and _PROPOSALS_LIST_CACHE.get("authority") != authority:
            return None
        return _clone_proposals_list_payload(payload)


def _with_source_dates(proposal: dict[str, Any]) -> dict[str, Any]:
    """Hydrate legacy local WhatsApp snapshots by exact referenced message IDs."""
    if proposal.get('origin') != 'local' or proposal.get('source') != 'whatsapp':
        return proposal
    ids = {str(value) for value in proposal.get('message_ids') or [] if value}
    evidence = [dict(row) for row in proposal.get('evidence') or [] if isinstance(row, dict)]
    dated = {str(row.get('id')) for row in evidence if source_instant(row.get('sent_at'))}
    missing = ids - dated
    if missing:
        from distr.core.db import WhatsAppMessage, get_session
        thread = str(proposal.get('source_thread_id') or '')
        with get_session() as db:
            rows = db.query(WhatsAppMessage).filter(WhatsAppMessage.message_id.in_(missing), WhatsAppMessage.jid == thread).all()
            for row in rows:
                at = source_instant(row.whatsapp_timestamp)
                if at:
                    evidence = [item for item in evidence if str(item.get('id')) != row.message_id]
                    evidence.append({'id': row.message_id, 'sent_at': at.isoformat()})
    return {**proposal, 'evidence': evidence}


def _dated_proposal(proposal: dict[str, Any]) -> dict[str, Any]:
    started = proposal_source_started_at(proposal)
    return {**proposal_expiry(proposal), 'source_started_at': started.isoformat() if started else None}


def _expiry_payload(payload: dict[str, Any]) -> dict[str, Any]:
    from distr.core.incoming.proposal_sync import followup_owner_conflict
    from distr.core.kanban.proposal_tickets import proposal_thread_link
    payload = _clone_proposals_list_payload(payload)
    accepted = _accepted_proposal_keys()
    current = _undismissed_proposals([row for row in payload.get('proposals') or [] if _proposal_handoff_key(row) not in accepted])
    payload['proposals'] = sorted((_dated_proposal(row) for row in current), key=proposal_source_order_key)
    payload['counts'] = {}
    for row in payload['proposals']:
        row.pop('linked_thread', None)
        row.pop('followup_thread', None)
        row.pop('thread_link_error', None)
        try:
            if isinstance(row.get('followup'), dict) and row['followup'].get('connection_id'):
                raise ValueError('Send this follow-up from Tensology to the customer machine that owns its thread.')
            if link := proposal_thread_link(row):
                row['linked_thread'] = link
                if row.get('origin') == 'tensology' and (reason := followup_owner_conflict(row, link['chat_id'])):
                    sync = payload.setdefault('sync', {})
                    sync['state'] = 'partial'
                    if reason not in (sync.get('error') or ''):
                        conflicts = sync.setdefault('conflicts', [])
                        conflict = {'proposal_id': str(row['id']), 'reason': reason}
                        if conflict not in conflicts:
                            conflicts.append(conflict)
            else:
                from distr.core.incoming.followups import followup_thread
                if match := followup_thread(row):
                    row['followup_thread'] = {'chat_id': match['thread_id'], 'status': match['status'],
                                              'reason': match['match_reason']}
        except ValueError as error:
            row['thread_link_error'] = str(error)
        source = row.get('source') or ''
        payload['counts'][source] = payload['counts'].get(source, 0) + 1
    if isinstance(payload.get('tensology'), dict):
        payload['tensology']['count'] = sum(row.get('origin') == 'tensology' for row in payload['proposals'])
    return payload


def _record_local_proposals(rows: list[dict[str, Any]]) -> None:
    """Insert once per exact source snapshot, never refresh its evidence clock."""
    from distr.core.db import IncomingProposalSnapshot, get_session
    from sqlalchemy.dialects.sqlite import insert
    with get_session() as db:
        for row in rows:
            if row.get('origin') != 'local' or not row.get('message_ids'):
                continue
            key = _proposal_handoff_key(row)
            existing = db.get(IncomingProposalSnapshot, key)
            if existing is not None:
                if row.get('needs_project') is True:
                    # Persist uncertainty across restarts without replacing the
                    # original evidence, media or source clock. Human corrections
                    # remain separate and continue to win at read time.
                    saved = json.loads(existing.snapshot)
                    for field in ('needs_project', 'project_id', 'project_name', 'candidate_projects', 'can_push_to_thread'):
                        saved[field] = row.get(field)
                    existing.snapshot = proposal_brief_json(saved)
                continue
            snapshot = proposal_brief_json(_with_source_dates(row))
            if snapshot:
                db.execute(insert(IncomingProposalSnapshot).values(key=key, snapshot=snapshot).on_conflict_do_nothing(index_elements=['key']))
        db.commit()


def _saved_local_proposals() -> list[dict[str, Any]]:
    from distr.core.db import IncomingProposalDismissal, IncomingProposalSnapshot, get_session
    out = []
    with get_session() as db:
        rows = (db.query(IncomingProposalSnapshot)
                .filter(~IncomingProposalSnapshot.key.in_(db.query(IncomingProposalDismissal.key)))
                .order_by(IncomingProposalSnapshot.created_at.desc()).limit(500).all())
        for row in rows:
            try:
                value = json.loads(row.snapshot)
                if isinstance(value, dict):
                    out.append(value)
            except (TypeError, ValueError):
                continue
    return out


def _proposal_matches_drop(proposal: dict[str, Any], *, keys: set[str], request_ids: set[int]) -> bool:
    if _proposal_handoff_key(proposal) in keys:
        return True
    pid = str(proposal.get("id") or "")
    if pid in keys:
        return True
    dedupe = str(proposal.get("dedupe_key") or "")
    if dedupe and dedupe in keys:
        return True
    tid = _tensology_id(pid)
    return tid is not None and tid in request_ids


def drop_cached_proposals(*, keys: list[str] | tuple[str, ...] | set[str] | None = None,
                          request_ids: list[Any] | tuple[Any, ...] | set[Any] | None = None) -> None:
    """Surgically remove proposals from the cached list without a Tensology refetch."""
    key_set = {str(k) for k in (keys or []) if str(k or "").strip()}
    id_set: set[int] = set()
    for value in request_ids or []:
        try:
            id_set.add(int(value))
        except (TypeError, ValueError):
            continue
    if not key_set and not id_set:
        return
    with _PROPOSALS_LIST_LOCK:
        payload = _PROPOSALS_LIST_CACHE.get("payload")
        if not isinstance(payload, dict):
            return
        proposals = [
            row for row in (payload.get("proposals") or [])
            if not _proposal_matches_drop(row, keys=key_set, request_ids=id_set)
        ]
        counts: dict[str, int] = {}
        for proposal in proposals:
            counts[proposal["source"]] = counts.get(proposal["source"], 0) + 1
        payload["proposals"] = proposals
        payload["counts"] = counts
        tensology = dict(payload.get("tensology") or {})
        tensology["count"] = sum(1 for p in proposals if p.get("origin") == "tensology")
        payload["tensology"] = tensology


AUTO_ACCEPT_DEFAULT_PROJECTS = (
    "Orbit", "Storefront", "Brightside", "Northwind", "MobileApp", "FieldOps",
    "BookingPortal", "DecisionsAI",
)
_MONEY_PATTERN = re.compile(
    r"(?ix)(?:\$\s?\d|\bR\s?\d[\d,. ]*\b|\b\d[\d,.]*\s?(?:usd|zar|eur|gbp|rand)\b|\b(?:usd|zar|eur|gbp)\s?\d"
    r"|\b(?:billing|bill(?:ed)?|payments?|pay(?:ing)?|invoices?|purchas\w*|buy(?:ing)?|subscriptions?|"
    r"paid\s+(?:service|plan|tier|api)|pricing|refunds?|charges?|credit\s?cards?|top[\s-]?up|spend\w*|costs?)\b)"
)
_RISK_PATTERN = re.compile(
    r"(?ix)\b(?:security|vulnerabilit\w*|exploit|deploy\w*\s+(?:to\s+)?prod\w*|prod(?:uction)?\s+deploy\w*|go[\s-]live"
    r"|release\s+to\s+prod\w*|delete\w*|drop(?:s|ped|ping)?\b|destroy\w*|truncate|wipe|purge|rm\s+-rf"
    r"|migrat\w*|force[\s-]?push|push\s+--force|secrets?|credentials?|passwords?|api[\s-]?keys?|tokens?"
    r"|legal|contracts?|gdpr|popia|compliance|send\s+to\s+(?:the\s+)?clients?|email\s+(?:the\s+)?clients?"
    r"|client[\s-]facing|customers?\s+email|newsletter)\b"
)


def _norm_project(name: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def _proposal_text(proposal: dict[str, Any]) -> str:
    parts = [proposal.get("title"), proposal.get("description"), proposal.get("summary")]
    for task in proposal.get("tasks") or []:
        parts.append(json.dumps(task, default=str) if isinstance(task, dict) else task)
    for ev in [*(proposal.get("evidence") or []), *(proposal.get("context_evidence") or []), *(proposal.get("attachments") or [])]:
        if isinstance(ev, dict):
            parts.extend(ev.get(field) for field in ('body', 'text', 'transcript', 'caption'))
    for key in ("budget", "cost", "amount", "estimated_amount", "price", "estimated_cost_usd", "risk", "risk_level", "labels", "tags"):
        if proposal.get(key) not in (None, "", [], {}):
            parts.append(f"{key} {proposal.get(key)}")
    return "\n".join(str(p) for p in parts if p)


def auto_accept_projects_setting(settings: dict[str, Any] | None = None) -> list[Any]:
    """Configured allowlist for auto-accept; empty falls back to the built-in own projects."""
    settings = settings if isinstance(settings, dict) else {}
    raw = settings.get("incoming_proposals_auto_accept_projects")
    if isinstance(raw, (list, tuple)) and raw:
        return list(raw)
    return list(AUTO_ACCEPT_DEFAULT_PROJECTS)


def auto_accept_skip_reason(proposal: dict[str, Any], settings: dict[str, Any]) -> str:
    """Empty when every enforced limit passes; otherwise why it still needs a human."""
    if str(proposal.get("origin") or "").lower() != "local":
        return "not a local proposal (Tensology/client requests always need review)"
    if not proposal.get("project_id"):
        return "no linked project"
    allow = auto_accept_projects_setting(settings)
    allowed_names: set[str] = set()
    allowed_ids: set[int] = set()
    for item in allow:
        text = str(item).strip()
        if text.isdigit():
            allowed_ids.add(int(text))
        elif _norm_project(text):
            allowed_names.add(_norm_project(text))
    if not allowed_names and not allowed_ids:
        allowed_names = {_norm_project(name) for name in AUTO_ACCEPT_DEFAULT_PROJECTS}
    try:
        proposal_id = int(proposal.get("project_id"))
    except (TypeError, ValueError):
        proposal_id = None
    if proposal_id not in allowed_ids and _norm_project(proposal.get("project_name")) not in allowed_names:
        return f"project {proposal.get('project_name') or '?'!r} is not on the own-projects allowlist"
    text = _proposal_text(proposal)
    for key in ("cost", "amount", "estimated_amount", "price", "estimated_cost_usd", "budget"):
        try:
            if float(proposal.get(key) or 0) > 0:
                return f"spend limit: {key} is above zero"
        except (TypeError, ValueError):
            return f"spend limit: unreadable {key}"
    money = _MONEY_PATTERN.search(text)
    if money:
        return f"spend limit: mentions {money.group(0).strip()!r}"
    risk = _RISK_PATTERN.search(text)
    if risk:
        return f"risk limit: mentions {risk.group(0).strip()!r}"
    if str(proposal.get("risk") or proposal.get("risk_level") or "").lower() in {"high", "critical"}:
        return "risk limit: marked high risk"
    return ""


def auto_accept_proposals(proposals: list[dict[str, Any]]) -> list[str]:
    """Opt-in handoff for the owner's own low-risk, no-spend proposals only.

    Called only from the server's 30-second loop, never from a list/GET. It
    uses the same durable, idempotent handoff as Create Thread; it never
    approves workflow gates or continues runs. Anything skipped stays in
    Incoming for a manual decision. The switch is reloaded before each handoff.
    """
    from distr.core.settings import load_settings_from_db
    import logging

    log = logging.getLogger(__name__)
    accepted = []
    if not _AUTO_ACCEPT_LOCK.acquire(blocking=False):
        return accepted
    try:
        for proposal in _undismissed_proposals(proposals):
            settings = load_settings_from_db()
            if settings.get("incoming_proposals_auto_accept") is not True:
                break
            key = _proposal_handoff_key(proposal)
            reason = auto_accept_skip_reason(proposal, settings)
            if reason:
                log.info("Auto-accept skipped proposal %s (%s): %s; left for review",
                         key, proposal.get("project_name") or "?", reason)
                continue
            try:
                with _HANDOFF_LOCK:
                    # Failed handoffs stay visible for manual retry. The
                    # background loop only starts previously unclaimed proposals.
                    if key in _accepted_proposal_keys(include_terminal=True):
                        continue
                chat_id = create_proposal_thread(proposal, start_work=True, _only_unclaimed=True)
                accepted.append(key)
                log.info("Auto-accept handed proposal %s (%s) to thread %s", key, proposal.get("project_name"), chat_id)
            except Exception:
                log.warning("Auto-accept failed for proposal %s; kept for review", key, exc_info=True)
    finally:
        _AUTO_ACCEPT_LOCK.release()
    if accepted:
        from distr.core.incoming.events import publish_incoming_change
        publish_incoming_change()
    return accepted


def run_auto_accept_cycle() -> list[str]:
    """Server-loop entry point: list without side effects, then auto-accept."""
    from distr.core.settings import load_settings_from_db

    if load_settings_from_db().get("incoming_proposals_auto_accept") is not True:
        return []
    listing = list_incoming_proposals()
    return auto_accept_proposals(list(listing.get("proposals") or []))


_TRIAGE_TTL = 600.0
_FORCED_TRIAGE_MIN_GAP = 30.0
# Memory cache supplements durable restoration receipts. Re-triage cannot drop
# a proposal the user explicitly restored.
_RESTORED_SNAPSHOTS: dict[str, dict[str, Any]] = {}


def _with_restored_snapshots(proposals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from distr.core.db import IncomingProposalRestoration, get_session

    durable = []
    with get_session() as db:
        for receipt in db.query(IncomingProposalRestoration).all():
            try:
                row = json.loads(receipt.snapshot)
                if isinstance(row, dict) and _proposal_handoff_key(row) == receipt.key:
                    durable.append(row)
            except (TypeError, ValueError):
                continue
    with _TRIAGE_LOCK:
        pinned = {**_RESTORED_SNAPSHOTS, **{_proposal_handoff_key(r): r for r in durable}}
    # The user's restored snapshot wins over regenerated wording for the same
    # exact source window. Do not collapse distinct windows in one conversation.
    def identity(row):
        ids = frozenset(str(v) for v in row.get('message_ids', []) if v)
        return (row.get('dedupe_key'), ids) if ids else _proposal_handoff_key(row)
    restored_windows = {identity(row) for row in pinned.values()}
    return [row for row in proposals if identity(row) not in restored_windows] + [_restored_card(r) for r in pinned.values()]


def _restored_card(snapshot: dict[str, Any]) -> dict[str, Any]:
    # Distinct message windows in one conversation need distinct DOM/action IDs.
    # Keep the original snapshot unchanged in storage and retain its source ID.
    if _tensology_id(snapshot.get('id')) is not None:
        return _dated_proposal(_with_source_dates(snapshot))
    return _dated_proposal(_with_source_dates({**snapshot, 'id': _proposal_handoff_key(snapshot),
            'original_proposal_id': snapshot.get('original_proposal_id') or snapshot.get('id')}))


def request_forced_triage() -> None:
    """Make the next _local_proposals call re-triage (subject to the forced-run gap)."""
    with _TRIAGE_LOCK:
        _TRIAGE_CACHE["force_next"] = True

# ── Re-exports from modularized proposals subpackage ──
from distr.core.incoming.proposals.triage import (
    _HANDOFF_IN_FLIGHT,
    _HANDOFF_LOCK,
    _TRIAGE_LOCK,
    _TRIAGE_SYSTEM,
    _UNSET,
    _candidate_projects,
    _covered_incoming_message,
    _group_conversations,
    _latest_conversation_context,
    _local_proposals,
    _parse_triage,
    _proposal_from_triage,
    _triage_conversations,
    _triage_model,
    _triage_prompt,
    _worth_triaging,
)
from distr.core.incoming.proposals.merge import (
    _MERGE_TITLE_SYSTEM,
    _attachment_dedupe_key,
    _combine_frac_proposals,
    _dedupe_preserve,
    _finish_merge,
    _merge_brief,
    _merge_key,
    _merge_original_keys,
    _merge_pending_keys,
    _merge_proposal_attachments,
    _merge_proposals,
    _merge_receipt,
    _mixed_merge_intent,
    _require_complete_merge,
    _require_merge_dismissals,
    _resume_prepared_merge_media,
    _save_mixed_merge_intent,
    _saved_merge_receipts,
    _verified_merge_keys,
    _write_merge_receipt,
    incoming_merge_recovery,
    merge_proposals,
    require_ready_merge_handoff,
    resume_mixed_proposal_merge,
    resume_proposal_merge,
    retry_upstream_proposal_merge,
)
from distr.core.incoming.proposals.dismissals import (
    _SECRET_FIELD_RE,
    _SECRET_PATTERNS,
    _SNAPSHOT_CTRL_RE,
    _SNAPSHOT_DROP_KEYS,
    _SNAPSHOT_IDENTITY_KEYS,
    _SNAPSHOT_MAX_BYTES,
    _SNAPSHOT_TAG_RE,
    _dismissal_snapshot_column_exists,
    _dismissal_targets,
    _dismissal_text,
    _dismissed_message_coverage,
    _persist_proposal_dismissal,
    _plain_snapshot,
    _proposal_from_legacy_dismissal,
    _proposal_prompt,
    _proposal_title_index,
    _redact_text,
    _resolve_dismissal_text,
    _sanitize_snapshot_value,
    _tensology_id,
    _undismiss_proposal,
    _undismissed_proposals,
    clear_rejected_merge_dismissal,
    dismiss_proposal,
    dismissal_receipt_keys,
    hide_dismissed_proposal,
    list_dismissed_proposals,
    proposal_brief_json,
    proposal_snapshot_json,
    record_remote_proposal_decision,
    undismiss_proposal,
)
from distr.core.incoming.proposals.handoff import (
    MergeHandoffPending,
    ProposalReviewChanged,
    ReviewedMergeAttachmentUnavailable,
    _accepted_proposal_keys,
    _client_issue_accepted,
    _create_proposal_thread,
    _existing_proposal_thread,
    _fetch_handoff_work_request,
    _proposal_handoff_key,
    _record_attachment_report,
    _record_proposal_handoff,
    _registered_merge_attachments,
    _require_merged_launch_attachments,
    _restore_local_merge_attachment,
    _review_key_for_handoff,
    _thread_merge_receipt,
    _unresolved_merge_file_failures,
    apply_project_corrections,
    create_proposal_thread,
    proposal_review_key,
    proposal_review_snapshot,
    proposal_thread_attachment_report,
    reassign_proposal_project,
    require_same_proposal_review,
    resolve_proposal_review,
    restore_reviewed_thread_merge_attachments,
    unavailable_thread_attachment_names,
)



def _scoped_proposals(rows):
    from distr.core.incoming.project_links import mail_project_links, source_project_index, proposal_in_scope
    from distr.core.incoming.proposal_sync import source_identity
    rows = apply_project_corrections(rows)
    index, result, seen = source_project_index(), [], set()
    manual_mail = mail_project_links()
    # Canonical shared records take precedence over local fallback snapshots.
    for row in sorted(rows, key=lambda item: item.get('origin') != 'tensology'):
        if row.get('origin') == 'tensology' and row.get('needs_project') and (row.get('source'), row.get('source_thread_id')) in manual_mail:
            continue
        if not proposal_in_scope(row, index, allow_review=True):
            if row.get('origin') == 'tensology':
                logging.getLogger(__name__).info('Incoming canonical proposal excluded by source scope: id=%s project_id=%s grants=%s',
                    row.get('id'), row.get('project_id'), sorted(index.get((row.get('source'), row.get('source_thread_id')), set())))
            continue
        try:
            key = source_identity(row)
        except ValueError:
            key = _proposal_handoff_key(row)
        if key not in seen:
            seen.add(key)
            result.append(row)
    return result


def list_incoming_proposals(*, limit: int = 100, refresh_local: bool = True, force: bool = False, reconcile_request_id: str | None = None) -> dict[str, Any]:
    """Use Tensology as proposal authority whenever its integration is configured."""
    from distr.core.incoming.proposal_sync import proposal_authority
    from distr.core.settings import load_settings_from_db
    from distr.core.tensology_client import TensologyApiError

    settings = load_settings_from_db()
    authority = proposal_authority(settings)
    if not force:
        cached = _cached_proposals_list(authority=authority)
        if cached is not None:
            cached['proposals'] = _scoped_proposals(cached.get('proposals') or [])
            cached['counts'] = {}
            for row in cached['proposals']:
                source = row.get('source') or ''
                cached['counts'][source] = cached['counts'].get(source, 0) + 1
            from distr.core.incoming.proposal_sync import last_result
            latest = last_result()
            if latest.get('state') != 'idle' and not (cached.get('tensology') or {}).get('error'):
                cached['sync'] = latest
            return _expiry_payload(cached)

    from distr.core.incoming.service import list_development_incoming
    from distr.core.incoming.project_links import mail_project_links

    proposals: list[dict[str, Any]] = []
    # Which messages each Tensology thread already covers. A local proposal is a
    # duplicate only when every one of its messages is already covered here, so
    # genuinely new work in the same conversation still surfaces.
    covered: dict[str, set[str]] = {}
    manual_mail = mail_project_links() if not authority else {}

    def cover(proposal):
        linked = manual_mail.get((proposal.get("source"), proposal.get("source_thread_id")))
        active = str(proposal.get('stored_status') or proposal.get('status') or '') in ACTIVE_STATUSES
        if not linked or not active or linked[0] == proposal.get("project_id"):
            covered.setdefault(proposal["dedupe_key"], set()).update(proposal.get("message_ids") or [])

    tensology_error = ""
    remote_rows = []
    remote_available = False
    sync_result = None
    try:
        from distr.core.tensology_client import fetch_pending_work_requests

        if force:
            # Incoming refresh reads existing project identities. Repository-wide
            # project publication has its own heartbeat and must not block this read.
            from distr.core.incoming.project_links import project_links
            project_links(force=True)

        project_map = _project_map()
        if force:
            from distr.core.incoming.proposal_sync import fetch_remote_proposals
            remote_rows = fetch_remote_proposals()
        else:
            remote_rows = fetch_pending_work_requests(include_decided=True, strict=True)
        remote_available = True
        from distr.core.incoming.proposal_sync import reconcile_decisions
        remote_rows, decision_errors = reconcile_decisions(remote_rows)
        logging.getLogger(__name__).info('Incoming canonical read: rows=%s active_ids=%s', len(remote_rows),
            [row.get('id') for row in remote_rows if str(row.get('stored_status') or row.get('status') or '') in ACTIVE_STATUSES])
        if decision_errors:
            tensology_error = 'Some proposal decisions are awaiting synchronization: ' + '; '.join(decision_errors)[:150]
        for row in remote_rows:
            proposal = _from_tensology(row, project_map)
            if proposal:
                # Tensology is canonical: keep every one (several proposals can
                # share a conversation).
                cover(proposal)
                if str(proposal.get('stored_status') or proposal.get('status') or '') in ACTIVE_STATUSES:
                    proposals.append(proposal)
        if authority and reconcile_request_id and not tensology_error:
            from distr.core.incoming.proposal_sync import acknowledge_canonical_refresh
            sync_result = acknowledge_canonical_refresh(reconcile_request_id)
    except TensologyApiError as exc:
        if authority or exc.code != "not_configured":
            tensology_error = str(exc)[:200]
    except Exception as exc:
        tensology_error = str(exc)[:200]

    if not authority:
        try:
            incoming = list_development_incoming(limit=limit, network=False) if refresh_local else {}
            if force and refresh_local:
                request_forced_triage()
                from distr.core.incoming.proposal_sync import wait_for_triage
                if remote_available:
                    wait_for_triage(reconcile_request_id)
            items = [row for row in incoming.get('items') or [] if not _covered_incoming_message(row, covered)]
            local = _local_proposals(items, settings) if refresh_local else list(_TRIAGE_CACHE.get("proposals") or [])
            _record_local_proposals(local)
            by_key = {_proposal_handoff_key(row): row for row in local}
            for saved in _saved_local_proposals():
                key = _proposal_handoff_key(saved)
                live = by_key.get(key)
                # Redacted durable records are a fallback, not a replacement for
                # richer live attachments. Only the original evidence clock wins.
                combined = {**saved, **live} if live else saved
                if live and any(source_instant(item.get('sent_at')) for item in saved.get('evidence') or [] if isinstance(item, dict)):
                    combined['evidence'] = saved['evidence']
                by_key[key] = combined
            local = _scoped_proposals(list(by_key.values()))
            if force and remote_available and not tensology_error:
                from distr.core.incoming.proposal_sync import reconcile
                remote_rows, sync_result = reconcile(apply_project_corrections(local), remote_rows, request_id=reconcile_request_id)
                proposals = []
                covered = {}
                for row in remote_rows:
                    shared = _from_tensology(row, _project_map())
                    if shared:
                        cover(shared)
                        if str(shared.get('stored_status') or shared.get('status') or '') in ACTIVE_STATUSES:
                            proposals.append(shared)
            for proposal in local:
                key = proposal["dedupe_key"]
                if key in covered:
                    ids = set(proposal.get("message_ids") or [])
                    if not ids or ids <= covered[key]:
                        continue  # already covered on Tensology — no duplicate
                proposals.append(proposal)
        except Exception as exc:
            tensology_error = tensology_error or str(exc)[:200]

    if not authority:
        proposals = _with_restored_snapshots(proposals)
    accepted = _accepted_proposal_keys()
    before_decisions = [row.get('id') for row in proposals if row.get('origin') == 'tensology']
    proposals = _undismissed_proposals([
        proposal for proposal in proposals if _proposal_handoff_key(proposal) not in accepted
    ])
    remaining = {row.get('id') for row in proposals}
    removed = [identity for identity in before_decisions if identity not in remaining]
    if removed:
        logging.getLogger(__name__).info('Incoming canonical proposals hidden by durable decisions: ids=%s', removed)
    id_counts: dict[str, int] = {}
    for row in proposals:
        id_counts[str(row.get('id'))] = id_counts.get(str(row.get('id')), 0) + 1
    proposals = [_restored_card(row) if row.get('origin') == 'local' and id_counts[str(row.get('id'))] > 1 else row for row in proposals]
    if not authority:
        proposals = apply_project_corrections(proposals)
    proposals = [_dated_proposal(_with_source_dates(row)) for row in _scoped_proposals(proposals)]
    proposals.sort(key=proposal_source_order_key)
    auto_accept = settings.get("incoming_proposals_auto_accept") is True
    # Auto-accept runs only from the server loop (run_auto_accept_cycle), never
    # from listing or opening the Incoming page.
    counts: dict[str, int] = {}
    for proposal in proposals:
        counts[proposal["source"]] = counts.get(proposal["source"], 0) + 1
    from distr.core.incoming.proposal_sync import last_result
    payload = {
        "can_review_local_imports": bool(authority),
        "proposals": proposals,
        "counts": counts,
        "auto_accept": auto_accept,
        "auto_accept_projects": auto_accept_projects_setting(settings),
        "sync": {**(sync_result or last_result()), "state": "partial", "error": tensology_error} if tensology_error else sync_result or last_result(),
        "tensology": {"error": tensology_error, "count": sum(1 for p in proposals if p["origin"] == "tensology")},
    }
    # A failed upstream read is not an authoritative empty inbox. Keep it
    # observable and retry on the next read instead of caching it indefinitely.
    return _expiry_payload(payload if tensology_error else _store_proposals_list_cache(payload, authority=authority))

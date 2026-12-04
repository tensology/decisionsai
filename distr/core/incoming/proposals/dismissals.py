"""Proposal snapshot sanitization/redaction, dismissal persistence, and undismissal."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Any

from distr.core.incoming.expiry import (
    ACTIVE_STATUSES,
    proposal_expiry,
    proposal_source_order_key,
    proposal_source_started_at,
    source_instant,
)
from distr.core.incoming.telegram_topics import split_telegram_source
from distr.core.incoming.proposals._runtime import prop_mod as _p

def _proposal_prompt(proposal: dict[str, Any]) -> str:
    lines = [str(proposal.get("title") or "Incoming request").strip()]
    if proposal.get('project_corrected'):
        lines += ['', f"Project: {proposal.get('project_name') or ''}",
                  'The user corrected this project assignment. Use the linked project for this work; the original brief below may name the previous project.']
    description = str(proposal.get("description") or "").strip()
    if description:
        lines += ["", description]
    tasks = _p()._normalize_tasks(proposal.get("tasks"))
    if tasks:
        rendered = []
        for task in tasks:
            if isinstance(task, dict):
                rendered.append(json.dumps(task, ensure_ascii=False))
            else:
                rendered.append(str(task))
        lines += ["", "Tasks:"] + [f"- {task}" for task in rendered if task]
    source = str(proposal.get("source_label") or proposal.get("source") or "").strip()
    participant = str(proposal.get("participant") or "").strip()
    if source:
        lines += ["", f"Source: {source}" + (f" — {participant}" if participant else "")]
    from distr.core.incoming.source_context import proposal_evidence_prompt

    return "\n".join(lines) + proposal_evidence_prompt(proposal)


def _tensology_id(proposal_id: Any) -> int | None:
    """Extract the numeric Tensology proposal id from an ``id`` like ``tensology:45``."""
    raw = str(proposal_id or "")
    if not raw.startswith("tensology:"):
        return None
    tail = raw.split(":", 1)[1]
    return int(tail) if tail.isdigit() else None


_SNAPSHOT_TAG_RE = re.compile(r"<[^>]{0,500}>")
_SNAPSHOT_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _plain_snapshot(value: Any, limit: int) -> str | None:
    """Plain text for the dismissal receipt: tags/control chars stripped, whitespace collapsed, truncated."""
    text = _SNAPSHOT_TAG_RE.sub(" ", str(value or ""))
    text = " ".join(_SNAPSHOT_CTRL_RE.sub(" ", text).split())
    if not text:
        return None
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


_SNAPSHOT_MAX_BYTES = 20_000
_SNAPSHOT_DROP_KEYS = {"attachments", "media", "files", "file_bytes", "bytes", "data", "base64", "raw",
                       "audio", "image", "images", "thumbnail", "avatar", "profile_picture", "html"}
_SECRET_PATTERNS = [
    re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\b(?:ghp|gho|ghs|ghu|github_pat)_[A-Za-z0-9_]{16,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{12,}"),
    re.compile(r"(?i)\b(password|passwd|pwd|secret|api[_-]?key|token|access[_-]?key)(\s*[:=]\s*)\S+"),
    re.compile(r"\b(?:\d[ -]?){13,19}\b"),
]
_SECRET_FIELD_RE = re.compile(r"(?i)(password|passwd|secret|api[_-]?key|token|credential|card)")


def _redact_text(text: str) -> str:
    for pattern in _SECRET_PATTERNS:
        if pattern.groups >= 2:
            text = pattern.sub(lambda m: f"{m.group(1)}{m.group(2)}[redacted]", text)
        else:
            text = pattern.sub("[redacted]", text)
    return text


# Identity fields must survive verbatim (WhatsApp ids look like card numbers).
_SNAPSHOT_IDENTITY_KEYS = {"id", "key", "dedupe_key", "source_thread_id", "message_ids", "conversation_key",
                           "sender", "source", "origin", "project_id", "chat_id", "created_at", "updated_at"}


def _sanitize_snapshot_value(value: Any, depth: int = 0, identity: bool = False, *, bounded: bool = True) -> Any:
    if identity and isinstance(value, (str, int, float, bool, type(None))):
        return value if not isinstance(value, str) or not bounded else value[:500]
    if identity and isinstance(value, (list, tuple)):
        return [str(v)[:500] if bounded else str(v) for v in (list(value)[:500] if bounded else value) if isinstance(v, (str, int, float))]
    if depth > (6 if bounded else 30):
        return None
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            key = str(k)
            if key.lower() in _SNAPSHOT_DROP_KEYS or key.startswith("_"):
                continue
            if (key not in _SNAPSHOT_IDENTITY_KEYS and _SECRET_FIELD_RE.search(key)
                    and isinstance(v, (str, int, float))):
                out[key] = "[redacted]"
                continue
            if key.lower() in {"body", "text", "caption"} and isinstance(v, str):
                from distr.core.incoming.source_context import safe_source_body

                v = safe_source_body(v)
            out[key] = _sanitize_snapshot_value(v, depth + 1, identity=key in _SNAPSHOT_IDENTITY_KEYS, bounded=bounded)
        return out
    if isinstance(value, (list, tuple)):
        return [_sanitize_snapshot_value(v, depth + 1, bounded=bounded) for v in (list(value)[:200] if bounded else value)]
    if isinstance(value, (bytes, bytearray)):
        return None
    if isinstance(value, str):
        text = value if not bounded or len(value) <= 4000 else value[:4000] + "…"
        return _redact_text(text)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _redact_text(str(value)[:500])


def proposal_brief_json(proposal: dict[str, Any]) -> str:
    """Full redacted durable brief, separate from the bounded display snapshot.

    Source references, requirements and acceptance tasks must survive a restart.
    Original media bytes still belong to the managed media store, never JSON.
    """
    return json.dumps(_sanitize_snapshot_value(proposal, bounded=False), ensure_ascii=False, default=str)


def proposal_snapshot_json(proposal: dict[str, Any]) -> str | None:
    """Redacted, size-capped JSON of the proposal, enough to re-show it identically."""
    snap = _sanitize_snapshot_value(proposal)
    if not isinstance(snap, dict):
        return None
    encoded = json.dumps(snap, ensure_ascii=False, default=str)
    # Shed the bulkiest optional fields first, then fall back to the core card fields.
    for field in ("messages", "conversation", "transcript", "context", "tasks", "description"):
        if len(encoded.encode()) <= _SNAPSHOT_MAX_BYTES:
            break
        snap.pop(field, None)
        encoded = json.dumps(snap, ensure_ascii=False, default=str)
    if len(encoded.encode()) > _SNAPSHOT_MAX_BYTES:
        core = {k: snap.get(k) for k in ("id", "origin", "source", "dedupe_key", "source_thread_id", "title",
                                          "summary", "project_id", "project_name", "needs_project", "candidate_projects",
                                          "source_context_message_ids", "message_ids", "created_at", "status", "stored_status")}
        core['evidence'] = [{'id': row.get('id'), 'sent_at': row.get('sent_at')} for row in snap.get('evidence') or [] if isinstance(row, dict)]
        core["summary"] = (str(core.get("summary") or "")[:2000]) or None
        core["message_ids"] = list(core.get("message_ids") or [])[:100]
        encoded = json.dumps(core, ensure_ascii=False, default=str)
        if len(encoded.encode()) > _SNAPSHOT_MAX_BYTES:
            return None
    return encoded


def _dismissal_snapshot_column_exists(db) -> bool:
    from sqlalchemy import text as sa_text
    try:
        rows = db.execute(sa_text("PRAGMA table_info(incoming_proposal_dismissals)")).fetchall()
    except Exception:
        return False
    return any(row[1] == "snapshot" for row in rows)


def _dismissal_text(value: Any, limit: int) -> str | None:
    """Plain, redacted, capped text for the receipt's title/summary columns."""
    text = _plain_snapshot(value, max(limit * 4, limit))
    if not text:
        return None
    return _plain_snapshot(_redact_text(text), limit)


def _resolve_dismissal_text(proposal: dict[str, Any], keys: list[str], db) -> tuple[str | None, str | None]:
    """Title/summary for a new receipt, never blank when anything knows it.

    Order: the proposal itself (request body / caller) -> in-memory triage + list
    caches -> an existing receipt row or its snapshot for the same key (so a
    later remote decision with an empty title never wipes a stored one).
    """
    def pick(row: dict[str, Any]) -> tuple[str | None, str | None]:
        return (_dismissal_text(row.get("title"), 200),
                _dismissal_text(row.get("summary") or row.get("description"), 500))

    title, summary = pick(proposal)
    if title and summary:
        return title, summary
    try:
        index = _proposal_title_index()
    except Exception:
        index = {}
    lookups = list(keys) + [str(proposal.get("id") or "")]
    for k in lookups:
        cached = index.get(k)
        if cached:
            t, s = pick(cached)
            title, summary = title or t, summary or s
            if title and summary:
                return title, summary
    try:
        from sqlalchemy import text as sa_text
        has_snapshot = _dismissal_snapshot_column_exists(db)
        for k in keys:
            cols = "title, summary" + (", snapshot" if has_snapshot else "")
            row = db.execute(sa_text(f"SELECT {cols} FROM incoming_proposal_dismissals WHERE key = :k"),
                             {"k": k}).fetchone()
            if row is None:
                continue
            title, summary = title or _dismissal_text(row[0], 200), summary or _dismissal_text(row[1], 500)
            if has_snapshot and row[2] and not (title and summary):
                try:
                    t, s = pick(json.loads(row[2]) or {})
                    title, summary = title or t, summary or s
                except (TypeError, ValueError, AttributeError):
                    pass
    except Exception:
        pass
    return title, summary


def _persist_proposal_dismissal(proposal: dict[str, Any], *, hide_history: bool = False) -> str:
    """Suppress local duplicates, optionally keeping the receipt out of dismissal history."""
    from sqlalchemy import text as sa_text
    from distr.core.db import IncomingProposalDismissal, IncomingProposalRestoration, get_session

    key = _p()._proposal_handoff_key(proposal)
    conversation_key = str(proposal.get("dedupe_key") or "")
    # Prefer an explicit channel:thread key so local triage of the same conversation
    # stays covered even when the Tensology id form was what the owner dismissed.
    source = str(proposal.get("source") or "").strip().lower()
    thread_id = str(proposal.get("source_thread_id") or "").strip()
    if source and thread_id:
        conversation_key = conversation_key or f"{source}:{thread_id}"
    message_ids = sorted({str(value) for value in proposal.get("message_ids", []) if value})
    tid_for_text = _tensology_id(proposal.get("id"))
    candidate_keys = [key] + ([f"tensology:{tid_for_text}"] if tid_for_text is not None else [])
    with get_session() as db:
        title, summary = _resolve_dismissal_text(proposal, candidate_keys, db)
        for receipt_key in candidate_keys:
            restored = db.get(IncomingProposalRestoration, receipt_key)
            if restored is not None:
                db.delete(restored)
        db.merge(IncomingProposalDismissal(
            key=key,
            conversation_key=conversation_key,
            message_ids=json.dumps(message_ids),
            title=title,
            summary=summary,
        ))
        # Also record the stable Tensology ticket id when present, so a later
        # pending refetch of tensology:N matches even if message windows differ.
        tensology_key = None
        tid = _tensology_id(proposal.get("id"))
        if tid is not None:
            tensology_key = f"tensology:{tid}"
            if tensology_key != key:
                db.merge(IncomingProposalDismissal(
                    key=tensology_key,
                    conversation_key=conversation_key,
                    message_ids=json.dumps(message_ids),
                    title=title,
                    summary=summary,
                ))
        if hide_history:
            columns = {row[1] for row in db.execute(sa_text('PRAGMA table_info(incoming_proposal_dismissals)'))}
            if 'history_hidden' in columns:
                db.flush()
                for receipt_key in {key, tensology_key} - {None}:
                    db.execute(sa_text('UPDATE incoming_proposal_dismissals SET history_hidden=1 WHERE key=:key'),
                               {'key': receipt_key})
        db.commit()
        try:
            snapshot = proposal_brief_json(proposal)
            if snapshot and _dismissal_snapshot_column_exists(db):
                for receipt_key in {key, tensology_key} - {None}:
                    # A thin caller (e.g. a remote decision without a title) must not
                    # replace a richer snapshot written by an earlier dismissal.
                    db.execute(sa_text("UPDATE incoming_proposal_dismissals SET snapshot = :s WHERE key = :k "
                                       "AND (snapshot IS NULL OR :rich)"),
                               {"s": snapshot, "k": receipt_key, "rich": 1 if _dismissal_text(proposal.get("title"), 200) else 0})
                db.commit()
        except Exception:  # snapshot is best-effort; the receipt is already durable
            import logging
            logging.getLogger(__name__).warning("Could not store dismissal snapshot", exc_info=True)
    with _p()._TRIAGE_LOCK:
        _p()._RESTORED_SNAPSHOTS.pop(key, None)
    return key


def record_remote_proposal_decision(event: dict[str, Any]) -> bool:
    """Honour a Tensology-side dismiss/send so local intake cannot recreate it.

    Called from the websocket handler when Tensology pushes proposal_decided.
    """
    if not isinstance(event, dict):
        return False
    status = str(event.get("status") or "").strip().lower()
    request_id = event.get("request_id")
    if request_id in (None, ""):
        return False
    try:
        tid = int(request_id)
    except (TypeError, ValueError):
        return False
    source = str(event.get("source") or "").strip().lower()
    thread_id = str(event.get("thread_id") or event.get("source_thread_id") or "").strip()
    message_ids = event.get("message_ids") or event.get("source_message_ids") or []
    if not isinstance(message_ids, list):
        message_ids = []
    proposal = {
        "id": f"tensology:{tid}",
        "dedupe_key": f"{source}:{thread_id}" if source and thread_id else f"tensology:{tid}",
        "source": source,
        "source_thread_id": thread_id,
        "message_ids": [str(v) for v in message_ids if v],
        "title": str(event.get("title") or ""),
    }
    if status not in {"dismissed", "sent_to_decisions", "approved"}:
        return False
    key = _persist_proposal_dismissal(proposal, hide_history=status != "dismissed")
    _p().drop_cached_proposals(keys={key, proposal["id"], proposal["dedupe_key"]}, request_ids=[tid])
    return True


def dismiss_proposal(proposal: dict[str, Any]) -> bool:
    """Persist a dismissal offline, while honoring an explicit upstream merge conflict."""
    if not str(proposal.get("id") or proposal.get("dedupe_key") or "").strip():
        raise ValueError("A proposal identity is required.")
    proposal_id = _tensology_id(proposal.get("id"))
    original_keys = {_p()._proposal_handoff_key(proposal)}
    upstream_error = None
    if proposal_id is not None:
        from distr.core.tensology_client import TensologyApiError, decide_work_request

        with _p()._HANDOFF_LOCK:
            _p()._merge_receipt(None, original_keys, protect_replacement=True)
        try:
            decide_work_request(proposal_id, "dismiss")
        except Exception as exc:
            if isinstance(exc, TensologyApiError) and exc.code in {"merge_source_reserved", "merge_handoff_pending"}:
                raise ValueError(str(exc)) from exc
            upstream_error = exc
            import logging
            logging.getLogger(__name__).warning(
                "Tensology dismiss sync failed for proposal %s: %s", proposal_id, exc,
            )
    with _p()._HANDOFF_LOCK:
        _p()._merge_receipt(None, original_keys, protect_replacement=True)
        key = _persist_proposal_dismissal(proposal)
    _p().drop_cached_proposals(
        keys={key, str(proposal.get("id") or ""), str(proposal.get("dedupe_key") or "")},
        request_ids=[proposal_id] if proposal_id is not None else [],
    )
    from distr.core.incoming.events import publish_incoming_change
    publish_incoming_change(request_id=proposal_id, status="dismissed")
    if upstream_error is not None:
        # Surface soft failure to callers that care, without undoing local dismiss.
        proposal.setdefault("_upstream_dismiss_error", str(upstream_error))
    return True


def clear_rejected_merge_dismissal(proposal: dict[str, Any]) -> None:
    """Clear the offline dismissal for a pending proposal whose merge blocked it."""
    from distr.core.db import IncomingProposalDismissal, get_session

    key = _p()._proposal_handoff_key(proposal)
    with _p()._HANDOFF_LOCK, get_session() as db:
        keys = {key} if db.get(IncomingProposalDismissal, key) is not None else set()
        message_ids = sorted({str(value) for value in proposal.get('message_ids') or [] if value})
        if proposal.get('dedupe_key') and message_ids:
            aliases = db.query(IncomingProposalDismissal.key).filter_by(
                conversation_key=proposal['dedupe_key'], message_ids=json.dumps(message_ids),
            ).filter(IncomingProposalDismissal.key.startswith('local:'))
            keys.update(value for (value,) in aliases)
        if not keys or any(keys & _p()._merge_original_keys(receipt) for _, receipt in _p()._saved_merge_receipts(db)):
            return
        removed = db.query(IncomingProposalDismissal).filter(IncomingProposalDismissal.key.in_(keys)).delete(
            synchronize_session=False,
        )
        if removed:
            db.commit()
            _p().invalidate_proposals_list_cache()


def dismissal_receipt_keys(proposal: dict[str, Any]) -> list[str]:
    """Receipt keys ``_persist_proposal_dismissal`` writes for this proposal (for Undo)."""
    key = _p()._proposal_handoff_key(proposal)
    keys = [key]
    tid = _tensology_id(proposal.get("id"))
    if tid is not None and f"tensology:{tid}" != key:
        keys.append(f"tensology:{tid}")
    return keys


def _proposal_title_index() -> dict[str, dict[str, Any]]:
    """Best-effort title lookup from in-memory caches only (no new storage)."""
    index: dict[str, dict[str, Any]] = {}
    rows: list[dict[str, Any]] = list(_p()._TRIAGE_CACHE.get("proposals") or [])
    payload = _p()._cached_proposals_list() or {}
    rows += list(payload.get("proposals") or [])
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            keys = dismissal_receipt_keys(row)
        except Exception:
            continue
        for k in keys:
            index.setdefault(k, row)
    return index


def list_dismissed_proposals(limit: int = 20) -> list[dict[str, Any]]:
    """Visible dismissal history; hidden receipts continue suppressing their source."""
    from itertools import islice
    from distr.core.db import IncomingProposalDismissal, get_session

    limit = max(1, min(int(limit or 20), 200))
    with get_session() as db:
        from sqlalchemy import text as sa_text
        columns = {r[1] for r in db.execute(sa_text('PRAGMA table_info(incoming_proposal_dismissals)'))}
        query = db.query(IncomingProposalDismissal)
        if 'history_hidden' in columns:
            query = query.filter(sa_text('COALESCE(history_hidden, 0) = 0'))
        merged_keys = {key for _, receipt in _p()._saved_merge_receipts(db) for key in _p()._merge_original_keys(receipt)}
        rows = islice((row for row in query.order_by(IncomingProposalDismissal.created_at.desc()).yield_per(100)
                       if row.key not in merged_keys), limit * 2)
        receipts = [(r.key, r.conversation_key, r.message_ids, r.created_at, r.title, r.summary) for r in rows]
    index = _proposal_title_index()
    out: list[dict[str, Any]] = []
    seen_twins: set[tuple[str, str, str]] = set()
    for key, conversation_key, message_ids, created_at, stored_title, stored_summary in receipts:
        twin = (conversation_key or "", message_ids or "[]", str(created_at)[:19])
        # A tensology:N twin written in the same dismissal collapses into one entry.
        if twin in seen_twins and key.startswith("tensology:"):
            continue
        seen_twins.add(twin)
        cached = index.get(key) or {}
        out.append({
            "key": key,
            "conversation_key": conversation_key or "",
            "created_at": (created_at.isoformat() + "Z") if created_at else None,
            # Stored snapshot first, then the in-memory cache; NULL legacy rows fall back to "title not stored".
            "title": stored_title or cached.get("title") or None,
            "summary": stored_summary or cached.get("summary") or cached.get("description") or None,
            "source": cached.get("source") or (conversation_key or "").split(":", 1)[0] or None,
            "title_recovered": bool(stored_title or cached.get("title")),
            "title_stored": bool(stored_title),
            "upstream_dismissed": key.startswith("tensology:"),
        })
        if len(out) >= limit:
            break
    return out


def hide_dismissed_proposal(key: str) -> dict[str, Any]:
    """Hide local history while retaining all durable source suppression."""
    from distr.core.db import IncomingProposalDismissal, get_session
    from sqlalchemy import text as sa_text

    key = str(key or '').strip()
    if not key:
        raise ValueError('A dismissal key is required.')
    with get_session() as db:
        row = db.get(IncomingProposalDismissal, key)
        targets = _dismissal_targets(row, db) if row else []
        for target in targets:
            db.execute(sa_text('UPDATE incoming_proposal_dismissals SET history_hidden=1 WHERE key=:key'),
                       {'key':target.key})
        db.commit()
    return {'key':key, 'hidden':bool(targets)}


def _dismissal_targets(row, db):
    """Only pair a local receipt with its same-window, same-action upstream twin."""
    from distr.core.db import IncomingProposalDismissal
    targets = [row]
    if row.conversation_key:
        siblings = db.query(IncomingProposalDismissal).filter(
            IncomingProposalDismissal.conversation_key == row.conversation_key,
            IncomingProposalDismissal.key != row.key).all()
        for other in siblings:
            if other.message_ids != row.message_ids:
                continue
            if row.key.startswith('tensology:') == other.key.startswith('tensology:'):
                continue
            if row.created_at and other.created_at and abs((row.created_at - other.created_at).total_seconds()) > 5:
                continue
            targets.append(other)
    return targets


def undismiss_proposal(key: str) -> dict[str, Any]:
    """Delete the local dismissal receipt(s) for ``key`` (and its tensology twin).

    Idempotent: an unknown key returns ``restored: False``. Never calls Tensology;
    ``upstream_dismissed`` tells the caller the upstream request may stay dismissed.
    """
    with _p()._HANDOFF_LOCK:
        return _undismiss_proposal(key)


def _undismiss_proposal(key: str) -> dict[str, Any]:
    from distr.core.db import IncomingProposalDismissal, IncomingProposalRestoration, get_session
    key = str(key or "").strip()
    if not key:
        raise ValueError("A dismissal key is required.")
    removed: list[str] = []
    title = None
    snapshot = None
    with get_session() as db:
        merged_keys = {key for _, receipt in _p()._saved_merge_receipts(db) for key in _p()._merge_original_keys(receipt)}
        if key in merged_keys:
            raise ValueError('This proposal was already merged into a Development thread.')
        row = db.get(IncomingProposalDismissal, key)
        if row is None:
            restored = db.get(IncomingProposalRestoration, key)
            if restored is not None:
                return {"restored": False, "key": key, "removed_keys": [],
                        "upstream_dismissed": _tensology_id(key) is not None,
                        "pending_retriage": False, "snapshot_restored": True,
                        "proposal": _p()._dated_proposal(_p()._with_source_dates(_p().apply_project_corrections([_p()._restored_card(json.loads(restored.snapshot))])[0]))}
        snapshot_raw = None
        if row is not None and _dismissal_snapshot_column_exists(db):
            from sqlalchemy import text as sa_text
            snapshot_raw = db.execute(sa_text(
                "SELECT snapshot FROM incoming_proposal_dismissals WHERE key = :k"), {"k": key}).scalar()
        if row is not None:
            title = row.title or (_proposal_title_index().get(key) or {}).get("title") or None
            targets = _dismissal_targets(row, db)
            if any(target.key in merged_keys for target in targets):
                raise ValueError('This proposal was already merged into a Development thread.')
            for target in targets:
                removed.append(target.key)
            # Resolve before deleting anything: restore is one atomic transition
            # from a dismissal to a durable, immediately usable proposal.
            candidates = []
            index = _proposal_title_index()
            for target in targets:
                raw = snapshot_raw if target.key == key else None
                if target.key != key and _dismissal_snapshot_column_exists(db):
                    from sqlalchemy import text as sa_text
                    raw = db.execute(sa_text('SELECT snapshot FROM incoming_proposal_dismissals WHERE key=:k'),
                                     {'k':target.key}).scalar()
                try:
                    stored = json.loads(raw) if raw else None
                except (TypeError, ValueError):
                    stored = None
                for candidate in (stored, index.get(target.key)):
                    if isinstance(candidate, dict) and _p()._proposal_handoff_key(candidate) in removed:
                        candidates.append(candidate)
            snapshot = max(candidates, key=lambda r: (bool(_dismissal_text(r.get('title'), 200)), len(r))) if candidates else _proposal_from_legacy_dismissal(row, db)
            snapshot_json = proposal_brief_json(snapshot)
            if not snapshot_json:
                raise ValueError('The saved proposal could not be restored. Its dismissal was retained.')
            snapshot = json.loads(snapshot_json)
            db.merge(IncomingProposalRestoration(key=_p()._proposal_handoff_key(snapshot), snapshot=snapshot_json))
            for target in targets:
                db.delete(target)
            db.commit()
    if not removed:
        return {"restored": False, "key": key, "removed_keys": [], "upstream_dismissed": False,
                "pending_retriage": False, "snapshot_restored": False}
    tids = [t for t in (_tensology_id(k) for k in removed) if t is not None]
    if isinstance(snapshot, dict):
        with _p()._TRIAGE_LOCK:
            snap_key = _p()._proposal_handoff_key(snapshot)
            _p()._RESTORED_SNAPSHOTS[snap_key] = snapshot
            current = [row for row in (_p()._TRIAGE_CACHE.get("proposals") or [])
                       if _p()._proposal_handoff_key(row) != snap_key]
            _p()._TRIAGE_CACHE["proposals"] = current + [snapshot]
        title = title or snapshot.get("title")
    _p().invalidate_proposals_list_cache()
    from distr.core.incoming.events import publish_incoming_change
    publish_incoming_change(request_id=tids[0] if tids else None, status="restored")
    return {"restored": True, "key": key, "removed_keys": removed, "upstream_dismissed": bool(tids),
            "title": title, "pending_retriage": False, "snapshot_restored": True,
            "proposal": _p()._dated_proposal(_p()._with_source_dates(_p().apply_project_corrections([_p()._restored_card(snapshot)])[0]))}


def _proposal_from_legacy_dismissal(row, db) -> dict[str, Any]:
    """Recover known receipt/source fields only; no model call or guessed scope."""
    from distr.core.db import WhatsAppMessage

    source, _, thread_id = (row.conversation_key or '').partition(':')
    source = source or 'unknown'
    ids = json.loads(row.message_ids or '[]')
    if not isinstance(ids, list):
        raise ValueError('Invalid saved source identity; dismissal retained.')
    ids = [str(v) for v in ids if v]
    proposal_id = row.key
    if _tensology_id(row.key) is None and re.search(r':[0-9a-f]{24}$', row.key):
        proposal_id = row.key.rsplit(':', 1)[0]
    proposal = {'id': proposal_id, 'origin': 'tensology' if _tensology_id(row.key) else 'local',
                'dedupe_key': row.conversation_key, 'source': source, 'source_label': source.title(),
                'source_thread_id': thread_id, 'message_ids': ids,
                'source_conversation': {'channel':source, 'thread_id':thread_id},
                'title': row.title or f'Restored {source.title()} proposal',
                'summary': row.summary or '', 'description': row.summary or '',
                'tasks': [], 'evidence': [], 'restored_from_receipt': True}
    if source == 'whatsapp' and ids:
        messages = db.query(WhatsAppMessage).filter(WhatsAppMessage.jid == thread_id,
                                                   WhatsAppMessage.message_id.in_(ids)).all()
        from distr.core.incoming.source_context import safe_source_body

        proposal['evidence'] = [{'id': m.message_id, 'body': safe_source_body(m.text or m.caption or ''),
                                 'direction': 'outbound' if m.from_me else 'inbound'} for m in messages]
    if source == 'whatsapp':
        from distr.core.kanban.whatsapp_intake_rules import resolve_whatsapp_link
        from distr.core.db.projects import Project
        link = resolve_whatsapp_link(thread_id)
        project = db.get(Project, link.project_id) if link.project_id else None
        if project is not None:
            proposal.update(project_id=project.id, project_name=project.name)
        if link.contact_name:
            proposal['participant'] = link.contact_name
    return proposal


def _dismissed_message_coverage() -> dict[str, set[str]]:
    from distr.core.db import IncomingProposalDismissal, get_session
    covered: dict[str, set[str]] = {}
    with get_session() as db:
        for row in db.query(IncomingProposalDismissal).all():
            if row.conversation_key:
                try:
                    covered.setdefault(row.conversation_key, set()).update(str(value) for value in json.loads(row.message_ids) if value)
                except (TypeError, ValueError):
                    pass
    return covered


def _undismissed_proposals(proposals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from distr.core.db import IncomingProposalDismissal, get_session

    with get_session() as db:
        receipts = db.query(IncomingProposalDismissal).all()
        keys = {row.key for row in receipts}
        covered: dict[str, set[str]] = {}
        exact_snapshots = set()
        for row in receipts:
            if row.conversation_key:
                try:
                    message_ids = {str(value) for value in json.loads(row.message_ids) if value}
                    covered.setdefault(row.conversation_key, set()).update(message_ids)
                    exact_snapshots.add((row.conversation_key, tuple(sorted(message_ids))))
                except (TypeError, ValueError):
                    pass

    out = []
    for proposal in proposals:
        if _p()._proposal_handoff_key(proposal) in keys:
            continue
        if proposal.get('origin') == 'tensology':
            ids = {str(value) for value in proposal.get('message_ids', []) if value}
            exact_receipt = bool(ids) and (proposal.get('dedupe_key'), tuple(sorted(ids))) in exact_snapshots
            if not exact_receipt or proposal.get('merge_source_reserved') is True:
                out.append(proposal)
            continue
        # A dismissed upstream request must not reappear through local triage.
        # New messages in the conversation are still eligible for new work.
        ids = {str(value) for value in proposal.get("message_ids", []) if value}
        if (ids and ids <= covered.get(str(proposal.get("dedupe_key") or ""), set())):
            continue
        out.append(proposal)
    return out


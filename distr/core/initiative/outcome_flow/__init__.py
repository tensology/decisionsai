"""Initiative outcome flows: Own-outcomes autopilot and the Standard Telegram loop.

Glue only. Every action routes to existing machinery:

* intake staging/acceptance  -> ``kanban.whatsapp_intake_approval`` (``_execute_ready``
  creates the ticket, Development thread and workflow run)
* client replies             -> ``workflow.reply_delivery.deliver_ticket_reply`` /
  ``_deliver_prepared`` (WhatsApp, Gmail, Mailshot adapters + idempotency ledger)
* thread follow-ups          -> ``initiative.action_handlers.control_development_thread``
  (``steer``)
* Incoming proposals         -> ``incoming.proposals.list_incoming_proposals`` /
  ``create_proposal_thread`` / ``dismiss_proposal``

Purpose: help the owner decide. Cards and round-ups surface the options, a
recommendation and what each choice leads to; execution then follows the posture.

Postures: ``observe`` (Quiet), ``operate`` (Standard), ``own`` (Own outcomes).
Own outcomes keeps the owner posted (announce, progress, finish/blocked) on the
chosen channel: Telegram, WhatsApp to their own number, voice, or log only.
All operator- and client-facing text passes through :func:`humanize`.
"""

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

SOURCE_LABELS = {
    "whatsapp": "WhatsApp",
    "gmail": "Gmail",
    "email": "Gmail",
    "mailshot": "Mailshot",
    "telegram": "Telegram",
    "jira": "Jira",
    "trello": "Trello",
    "tensology": "Tensology",
}
SOURCE_TOGGLES = {
    "whatsapp": "initiative_scan_whatsapp",
    "gmail": "initiative_scan_email",
    "email": "initiative_scan_email",
    "mailshot": "initiative_scan_email",
    "telegram": "initiative_scan_telegram",
    "jira": "initiative_scan_external_boards",
    "trello": "initiative_scan_external_boards",
}
FLOW_TTL_S = 3 * 24 * 3600
_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# Settings / posture helpers
# ---------------------------------------------------------------------------

def load_settings() -> dict[str, Any]:
    try:
        from distr.core.utils import load_settings_from_db

        return dict(load_settings_from_db() or {})
    except Exception:
        logger.debug("outcome_flow: settings unavailable", exc_info=True)
        return {}


def current_level(settings: dict[str, Any] | None = None) -> str:
    from distr.core.initiative.policy import migrate_initiative_level

    settings = load_settings() if settings is None else settings
    return migrate_initiative_level(str(settings.get("initiative_level") or "operate"))


def _flag(settings: dict[str, Any], key: str, default: bool = False) -> bool:
    value = settings.get(key, default)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def normalize_source(source: Any, provider: Any = None) -> str:
    raw = str(provider or source or "").strip().lower()
    if raw in {"mailshot", "tensology_mail", "tensology-mail"}:
        return "mailshot"
    if raw in {"gmail", "email", "google"}:
        return "gmail"
    return raw or "unknown"


def source_label(source: Any) -> str:
    return SOURCE_LABELS.get(normalize_source(source), str(source or "the original channel").title())


def source_enabled(source: Any, settings: dict[str, Any]) -> bool:
    key = SOURCE_TOGGLES.get(normalize_source(source))
    return True if key is None else _flag(settings, key, True)


def telegram_allowed(settings: dict[str, Any]) -> bool:
    return _flag(settings, "initiative_allow_telegram", False)


# ---------------------------------------------------------------------------
# Humanized text
# ---------------------------------------------------------------------------

_TRACEBACK_RE = re.compile(r"Traceback \(most recent call last\):.*", re.S)
_JSON_RE = re.compile(r"[\{\[][^\{\}\[\]]*[\"'][A-Za-z_]+[\"']\s*:[^\{\}]*[\}\]]", re.S)
_ID_PHRASE_RE = re.compile(
    r"\b(ticket|run|workflow run|thread|development thread|chat|turn|proposal|request|step|job|task)\s*#?\s*\d+\b",
    re.I,
)
_HASH_NUM_RE = re.compile(r"#\d+\b")
_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_HEX_RE = re.compile(r"\b[0-9a-f]{12,}\b", re.I)
_TOKEN_RE = re.compile(r"\b(?:wi|oc|ip|wa):[A-Za-z0-9_-]+(?::[a-z]+)?\b")
_PATH_RE = re.compile(r"(?:/[\w.\-]+){2,}")
_EXC_RE = re.compile(r"\b[A-Z][A-Za-z]+(?:Error|Exception)\b:?")
_CODE_RE = re.compile(r"`+")
_BOLD_RE = re.compile(r"\*\*|__")


def humanize(text: Any, *, max_len: int = 900, strict: bool = True) -> str:
    """Strip technical noise from text.

    ``strict`` (operator Telegram text) also removes internal IDs, hashes and
    paths. Client-facing bodies use ``strict=False`` so legitimate references a
    client may need (order numbers, phone numbers) survive; JSON, tracebacks,
    internal tokens and markdown are always removed.
    """
    raw = str(text or "")
    raw = _TRACEBACK_RE.sub("", raw)
    raw = _JSON_RE.sub("", raw)
    raw = _UUID_RE.sub("", raw)
    raw = _TOKEN_RE.sub("", raw)
    if strict:
        raw = _ID_PHRASE_RE.sub(
            lambda m: "the work" if m.group(1).lower() in {"run", "workflow run", "chat", "turn", "step", "job"}
            else m.group(1).split()[-1],
            raw,
        )
        raw = _HASH_NUM_RE.sub("", raw)
        raw = _HEX_RE.sub("", raw)
        raw = _PATH_RE.sub("", raw)
    raw = _EXC_RE.sub("a hiccup:", raw)
    raw = _CODE_RE.sub("", raw)
    raw = _BOLD_RE.sub("", raw)
    lines = [re.sub(r"[ \t]{2,}", " ", line).strip(" \t") for line in raw.splitlines()]
    out = "\n".join(lines)
    out = re.sub(r"\n{3,}", "\n\n", out).strip()
    out = re.sub(r"[ \t]+([.,!?])", r"\1", out)
    if len(out) > max_len:
        out = out[: max_len - 1].rsplit(" ", 1)[0].rstrip(",;:") + "…"
    return out


def client_body(text: Any) -> str:
    """Client-facing text: no JSON, tracebacks or internal tokens; references kept."""
    return humanize(text, max_len=4000, strict=False)


def looks_technical(text: Any) -> bool:
    """True when text still carries IDs, JSON, tokens or tracebacks."""
    raw = str(text or "")
    return bool(
        _TRACEBACK_RE.search(raw) or _JSON_RE.search(raw) or _UUID_RE.search(raw)
        or _TOKEN_RE.search(raw) or _HASH_NUM_RE.search(raw) or _HEX_RE.search(raw)
        or "`" in raw or "**" in raw
    )


def _first_name(contact: Any) -> str:
    raw = str(contact or "").strip()
    if not raw:
        return "the client"
    if "<" in raw:
        raw = raw.split("<", 1)[0].strip().strip('"') or raw
    if "@" in raw and " " not in raw:
        raw = raw.split("@", 1)[0].replace(".", " ").title()
    if re.fullmatch(r"[+\d\s()-]{6,}", raw):
        return "the client"
    return raw


def _preview(text: Any, limit: int = 220) -> str:
    clean = humanize(text, max_len=limit)
    return " ".join(clean.split())


# ---------------------------------------------------------------------------
# Durable flow state + audit
# ---------------------------------------------------------------------------

def _data_dir() -> Path:
    base = os.environ.get("DECISIONS_DB_DIR") or os.path.expanduser("~/.decisions")
    path = Path(base)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _state_path() -> Path:
    return _data_dir() / "initiative_outcome_flows.json"


def _load_state() -> dict[str, Any]:
    try:
        data = json.loads(_state_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(state: dict[str, Any]) -> None:
    now = time.time()
    flows = state.get("flows") or {}
    state["flows"] = {k: v for k, v in flows.items() if now - float(v.get("updated", now)) < FLOW_TTL_S}
    tmp = _state_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(state, default=str, indent=1), encoding="utf-8")
    tmp.replace(_state_path())


def _flow_key(*parts: Any) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:12]


def save_flow(key: str, *, expected_status: str | None = None, **fields: Any) -> dict[str, Any] | None:
    with _LOCK:
        state = _load_state()
        flows = state.setdefault("flows", {})
        flow = dict(flows.get(key) or {})
        if expected_status is not None and flow.get("status", "") != expected_status:
            return None
        flow.update(fields)
        flow["updated"] = time.time()
        flow.setdefault("created", flow["updated"])
        flow.setdefault("key", key)
        flows[key] = flow
        _save_state(state)
        return flow


def get_flow(key: str) -> dict[str, Any] | None:
    return (_load_state().get("flows") or {}).get(key)


def find_workflow_reply_review(ticket_id: int, workflow: dict) -> dict[str, Any] | None:
    """Return the review already created for this exact workflow run and turn."""
    for key, flow in (_load_state().get("flows") or {}).items():
        if (not isinstance(flow, dict) or flow.get("kind") != "reply" or flow.get("ticket_id") != ticket_id
                or flow.get("approval_context") != workflow):
            continue
        status = flow.get("status")
        if status == "notification_failed":
            continue
        return {"delivered": status == "sent", "unconfirmed": status in {"sending", "unconfirmed"},
                "pending_approval": status in {"awaiting_decision", "continuing", "checking", "confirming", "awaiting_rework"},
                "telegram_flow_key": key, "channel": flow.get("source")}
    return None


def posture_handles_reply(ticket_id: Any) -> bool:
    """True when the Initiative flow already sent this ticket's client update or holds it for the owner."""
    live = {"awaiting_decision", "continuing", "checking", "confirming", "awaiting_rework", "sending", "sent", "unconfirmed"}
    for flow in (_load_state().get("flows") or {}).values():
        if flow.get("kind") == "reply" and str(flow.get("ticket_id")) == str(ticket_id) and flow.get("status") in live:
            return True
    return False


def latest_open_flow() -> tuple[str, dict[str, Any]] | None:
    flows = _load_state().get("flows") or {}
    open_flows = [
        (k, v) for k, v in flows.items()
        if v.get("status") in {"awaiting_decision", "continuing", "checking"} and v.get("chat_id")
    ]
    if not open_flows:
        return None
    return max(open_flows, key=lambda kv: float(kv[1].get("updated", 0)))


def audit(event: str, *, orchestrator_scope: dict[str, int] | None = None, **payload: Any) -> None:
    """Append-only audit of every autopilot action and client send (full content)."""
    scope = orchestrator_scope or {}
    record = {"ts": datetime.now().astimezone().isoformat(), "event": event, **payload, **scope}
    logger.warning("InitiativeOutcomeAudit %s", json.dumps(record, default=str))
    try:
        log_dir = _data_dir() / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        with (log_dir / "initiative_outcome_audit.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, default=str) + "\n")
    except Exception:
        logger.debug("outcome audit file write failed", exc_info=True)
    try:
        from distr.core.orchestrator import emit_event

        emit_event(source="initiative", event_type=f"outcome_{event}", status=str(payload.get("status") or event),
                   summary=str(payload.get("summary") or event)[:300], payload=record, **scope)
    except Exception:
        logger.debug("outcome audit event not recorded", exc_info=True)


# ---------------------------------------------------------------------------
# Telegram helpers
# ---------------------------------------------------------------------------

def _telegram_manager():
    try:
        from distr.core.kanban.ticket_workflow_engagement import _telegram_manager_from_app

        return _telegram_manager_from_app()
    except Exception:
        return None


def send_telegram(text: str, *, reply_markup: dict | None = None, settings: dict[str, Any] | None = None,
                  require_toggle: bool = True, interaction_token: str | None = None,
                  force_reply: bool = False) -> bool:
    settings = load_settings() if settings is None else settings
    if require_toggle and not telegram_allowed(settings):
        return False
    resume_key = str((settings or {}).get("resume_idempotency_key") or "")
    if resume_key:
        from distr.core.resume_recovery import side_effect_decision

        decision = side_effect_decision(resume_key, channel="telegram")
        if decision == "already_sent":
            return True
        if decision == "ask_user":
            logger.warning("Telegram send %s has no receipt; not resending", resume_key)
            return False
    manager = _telegram_manager()
    if not manager:
        return False
    body = humanize(text, max_len=3500)
    markup = {"force_reply": True, "selective": True} if force_reply else reply_markup
    kwargs: dict[str, Any] = {}
    if markup:
        kwargs["reply_markup"] = markup
    if interaction_token:
        kwargs["interaction_token"] = interaction_token
    try:
        try:
            ok = bool(manager.send_to_telegram(body, **kwargs) if kwargs else manager.send_to_telegram(body))
        except TypeError:
            ok = bool(manager.send_to_telegram(body, reply_markup=markup) if markup
                      else manager.send_to_telegram(body))
    except Exception:
        logger.warning("outcome_flow: Telegram send failed", exc_info=True)
        return False
    mid = getattr(manager, "last_telegram_message_id", None)
    if (ok and interaction_token and str(interaction_token).startswith(OC_CARD_PREFIX) and mid
            and not str(interaction_token).startswith("oc-card:pi-write:")):
        record_card_message(str(interaction_token)[len(OC_CARD_PREFIX):], mid,
                            getattr(manager, "last_telegram_chat_id", None))
    if ok and resume_key:
        from distr.core.resume_recovery import record_side_effect_receipt

        record_side_effect_receipt(resume_key, str(mid or "sent"))
    return ok


def _kb(*rows: list[tuple[str, str]]) -> dict[str, Any]:
    return {"inline_keyboard": [[{"text": label, "callback_data": data} for label, data in row] for row in rows]}


OC_CARD_PREFIX = "oc-card:"
DRAFT_CARD_KIND = "initiative_approval_card"
REWORK_PROMPT = "What should I change?"
CANCELLED_REPLACED_TEXT = "Cancelled — replaced by newer card"
SUPERSEDED_TEXT = CANCELLED_REPLACED_TEXT
FORCE_REPLY = {"force_reply": True, "selective": True}
# A Rework prompt waits this long for an answer. After that a message is no longer taken as the
# answer, so an old tap cannot swallow what the owner says next.
REWORK_TTL_S = 20 * 60
_TERMINAL_FLOW = {"sent", "sending", "unconfirmed", "superseded", "cancelled"}


def _as_telegram_id(value: Any) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def record_card_message(key: str, message_id: Any, chat_id: Any = None) -> None:
    """Remember a Telegram message id so a later Rework or cancel can edit that card."""
    mid = _as_telegram_id(message_id)
    if not mid or not key:
        return
    key = str(key).removeprefix(OC_CARD_PREFIX)
    if key.startswith("pi-write:"):
        from distr.core.initiative.pi_write_proposals import record_card_delivery

        record_card_delivery(int(key.split(":", 1)[1]), mid, chat_id)
        return
    flow = get_flow(key)
    if not flow:
        return
    if flow.get("kind") == DRAFT_CARD_KIND and _as_telegram_id(chat_id) != flow.get("telegram_chat_id"):
        return
    ids = [int(x) for x in (flow.get("telegram_message_ids") or []) if _as_telegram_id(x)]
    if mid not in ids:
        ids.append(mid)
    fields: dict[str, Any] = {"telegram_message_ids": ids}
    cid = chat_id if chat_id is not None else flow.get("telegram_chat_id")
    if cid is not None:
        fields["telegram_chat_id"] = cid
    saved = save_flow(key, **fields)
    if saved and saved.get("kind") == DRAFT_CARD_KIND:
        _render_draft_decision(saved)


def track_draft_card(draft_id: str, recipient: Any, label: str) -> str | None:
    """Correlate the relay receipt with the exact Initiative draft and recipient."""
    owner = _as_telegram_id(recipient)
    if owner is None:
        return None
    key = f"initiative-draft:{draft_id}"
    try:
        save_flow(key, kind=DRAFT_CARD_KIND, telegram_chat_id=owner, draft_label=humanize(label, max_len=250))
    except OSError:
        logger.warning("Could not retain the Initiative card correlation", exc_info=True)
        return None
    return OC_CARD_PREFIX + key


def settle_draft_card(draft_id: str, *, approved: bool) -> None:
    try:
        key = f"initiative-draft:{draft_id}"
        flow = get_flow(key)
        if flow and flow.get("kind") == DRAFT_CARD_KIND:
            decision = "Approved" if approved else "Declined"
            saved = save_flow(key, draft_decision=decision)
            if saved:
                _render_draft_decision(saved)
    except Exception:
        logger.warning("Could not update the Initiative approval card", exc_info=True)


def settle_source_reply_flows(draft_id: str, *, approved: bool) -> int:
    """Retire any Telegram approval/reply cards tied to a SourceReplyDraft handled elsewhere."""
    settled = 0
    draft_key = str(draft_id or "").strip()
    if not draft_key:
        return 0
    settle_draft_card(draft_key, approved=approved)
    try:
        flows = (_load_state().get("flows") or {}).items()
        live_statuses = {"awaiting_decision", "continuing", "checking", "confirming", "awaiting_rework"}
        target_status = "sent" if approved else "cancelled"
        for key, flow in list(flows):
            if not isinstance(flow, dict):
                continue
            if str(flow.get("draft_id") or "").strip() != draft_key:
                continue
            if str(flow.get("status") or "").strip().lower() not in live_statuses:
                continue
            client = str(flow.get("client") or "the client").strip()
            src = str(flow.get("source") or "the original channel").strip()
            card_text = (
                f"Sent to {client} on {src}."
                if approved
                else CANCELLED_REPLACED_TEXT
            )
            saved = save_flow(key, status=target_status)
            _edit_flow_cards(key, saved or flow, text=card_text)
            settled += 1
    except Exception:
        logger.warning("Could not settle Telegram cards for source reply draft %s", draft_key, exc_info=True)
    return settled


def _render_draft_decision(flow: dict[str, Any]) -> None:
    decision = flow.get("draft_decision")
    if not decision or not flow.get("telegram_message_ids"):
        return
    manager = _telegram_manager()
    owner = _as_telegram_id(getattr(manager, "telegram_user_id", None))
    if owner != flow.get("telegram_chat_id"):
        return
    label = flow.get("draft_label")
    _edit_flow_cards(flow["key"], flow, text=f"{decision}. {label}" if label else f"{decision}.")


def edit_telegram(text: str, *, message_id: Any, chat_id: Any = None,
                  reply_markup: dict | None = None, settings: dict[str, Any] | None = None,
                  require_toggle: bool = True, interaction_token: str | None = None) -> bool:
    settings = load_settings() if settings is None else settings
    if require_toggle and not telegram_allowed(settings):
        return False
    manager = _telegram_manager()
    if not manager or not hasattr(manager, "edit_telegram_message"):
        return False
    try:
        return bool(manager.edit_telegram_message(
            text, message_id=message_id, chat_id=chat_id,
            reply_markup={"inline_keyboard": []} if reply_markup is None else reply_markup,
            **({"interaction_token": interaction_token} if interaction_token else {}),
        ))
    except Exception:
        logger.warning("outcome_flow: Telegram card edit failed", exc_info=True)
        return False



def _send_failure_text(exc: BaseException) -> str:
    """One short status line; never double up 'Nothing was sent'."""
    reason = str(exc or "").strip()
    reason = re.sub(r"^(Nothing was sent[:.]\s*)+", "", reason, flags=re.I).strip()
    if reason.lower().startswith("couldn't send:"):
        return reason
    return f"Couldn't send: {reason or 'the send failed.'}"


def _retire_other_cards(flow: dict[str, Any] | None, keep_id: Any, chat_id: Any = None) -> None:
    """Strip buttons from older cards in this flow so only the current one stays live."""
    keep = _as_telegram_id(keep_id)
    cid = chat_id if chat_id is not None else (flow or {}).get("telegram_chat_id")
    for other in (flow or {}).get("telegram_message_ids") or []:
        oid = _as_telegram_id(other)
        if oid and oid != keep:
            _edit_card_once(flow, oid, CANCELLED_REPLACED_TEXT, cid)


def _reply_on_card(text: str, *, message_id: Any = None, chat_id: Any = None,
                   flow: dict[str, Any] | None = None, reply_markup: dict[str, Any] | None = None,
                   retire_others: bool = True, interaction_token: str | None = None) -> dict[str, Any]:
    """Edit the tapped card in place. Fall back to a new message if the edit fails."""
    markup = {"inline_keyboard": []} if reply_markup is None else reply_markup
    mid = _as_telegram_id(message_id)
    if not mid:
        ids = (flow or {}).get("telegram_message_ids") or []
        mid = _as_telegram_id(ids[-1]) if ids else None
    if chat_id is None:
        chat_id = (flow or {}).get("telegram_chat_id")
    edited = bool(mid) and edit_telegram(text, message_id=mid, chat_id=chat_id, reply_markup=markup)
    if retire_others:
        _retire_other_cards(flow, mid, chat_id)
    out: dict[str, Any] = {"text": text}
    if reply_markup is not None:
        out["reply_markup"] = reply_markup
    if interaction_token:
        out["interaction_token"] = interaction_token
    if edited:
        out["suppress"] = True
        out["edit_message_id"] = mid
    return out


def _edit_card_once(flow: dict[str, Any] | None, mid: Any, text: str, chat_id: Any = None) -> bool:
    """Edit a card to ``text`` unless it already shows it.

    Telegram answers 400 "message is not modified" for a repeat edit, which used to
    log four relay errors per rework and could not tell a real failure from a repeat.
    """
    key = (flow or {}).get("key")
    current = (get_flow(key) if key else flow) or flow or {}
    done = dict(current.get("edited_cards") or {})
    if done.get(str(mid)) == text:
        return True
    ok = edit_telegram(text, message_id=mid, chat_id=chat_id)
    if ok and key:
        done[str(mid)] = text
        save_flow(key, edited_cards=done)
    return ok


def _edit_flow_cards(key: str, flow: dict[str, Any] | None = None, text: str = SUPERSEDED_TEXT) -> None:
    flow = flow or get_flow(key) or {}
    chat_id = flow.get("telegram_chat_id")
    for mid in flow.get("telegram_message_ids") or []:
        _edit_card_once({**flow, "key": flow.get("key") or key}, mid, text, chat_id)


def _supersede_flow(key: str, flow: dict[str, Any] | None = None, *, status: str = "superseded") -> dict[str, Any] | None:
    saved = save_flow(key, status=status)
    _edit_flow_cards(key, saved or flow or get_flow(key))
    return saved


def latest_awaiting_rework() -> tuple[str, dict[str, Any]] | None:
    flows = _load_state().get("flows") or {}
    now = time.time()
    open_flows = [(k, v) for k, v in flows.items()
                  if v.get("status") == "awaiting_rework" and now - float(v.get("updated", 0)) < REWORK_TTL_S]
    if not open_flows:
        return None
    return max(open_flows, key=lambda kv: float(kv[1].get("updated", 0)))


def _is_group_destination(destination: Any, envelope: dict[str, Any] | None = None) -> bool:
    env = envelope or {}
    resolved = env.get("resolved_target") if isinstance(env.get("resolved_target"), dict) else {}
    dest = destination if isinstance(destination, dict) else {}
    raw = str(dest.get("id") or dest.get("jid") or dest.get("thread_id") or resolved.get("chat_id")
              or (destination if isinstance(destination, str) else "") or "")
    return raw.endswith("@g.us") or bool(env.get("is_group") or resolved.get("is_group"))


def _saved_whatsapp_contact_name(target: dict[str, Any] | None) -> str:
    target = target or {}
    jid = str(target.get("jid") or target.get("id") or target.get("thread_id") or "")
    if not jid:
        return ""
    try:
        from distr.core.db import get_session
        from distr.core.incoming.source_reply import _linked_whatsapp_contact_name

        with get_session() as db:
            return _linked_whatsapp_contact_name(db, jid) or ""
    except Exception:
        logger.debug("outcome_flow: contact display name lookup failed", exc_info=True)
        return ""


def thread_contact_name(target: dict[str, Any] | None, label: str = "") -> str:
    """Decisions contact display name for a 1:1 chat; never the raw WhatsApp label."""
    target = target or {}
    names = [str(n).strip() for n in (target.get("recipient_names") or []) if str(n).strip()]
    if names:
        return ", ".join(names)
    saved = _saved_whatsapp_contact_name(target)
    if saved:
        return saved
    if _is_group_destination(target):
        return str(label or "").strip()
    return ""


# ---------------------------------------------------------------------------
# Intake (WhatsApp / Gmail / Mailshot linked batches)
# ---------------------------------------------------------------------------

def _intake_context(token: str) -> dict[str, Any]:
    try:
        from distr.core.kanban.whatsapp_intake_approval import _row

        row = _row(token) or {}
        payload = json.loads(row.get("intake_json") or "{}") or {}
    except Exception:
        payload = {}
    meta = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    source = normalize_source(payload.get("source"), meta.get("email_provider"))
    client = _first_name(meta.get("contact_name") or meta.get("email_sender") or payload.get("source_user_id"))
    return {
        "source": source,
        "source_label": source_label(source),
        "client": client,
        "project": str(meta.get("linked_project_name") or "").strip(),
        "project_id": meta.get("linked_project_id"),
        "client_ids": [str(v) for v in (meta.get("contact_name"), meta.get("email_sender"), payload.get("source_user_id"),
                                        payload.get("source_thread_id"), meta.get("jid")) if v],
        "summary": _preview(payload.get("user_text") or "", 280),
    }


def _intake_set_aside(ctx: dict[str, Any]) -> str:
    """Why this incoming work is set aside (ignored project or client), or ''."""
    try:
        from distr.core.initiative import attention

        entry = attention.client_ignored(*(ctx.get("client_ids") or []), ctx.get("client"), source=ctx.get("source") or "")
        if entry:
            return f"you asked me not to worry about {entry.get('label') or ctx.get('client') or 'this client'}"
        if attention.project_ignored(ctx.get("project_id"), ctx.get("project")):
            return f"you asked me to set {ctx.get('project') or 'that project'} aside"
    except Exception:
        logger.debug("outcome_flow: attention lookup for intake failed", exc_info=True)
    return ""


def intake_card(token: str, ctx: dict[str, Any] | None = None) -> dict[str, Any]:
    ctx = ctx or _intake_context(token)
    project = f" for {ctx['project']}" if ctx.get("project") else ""
    text = (
        f"Something new just came in from {ctx['client']} on {ctx['source_label']}{project}.\n\n"
        f"In short: {ctx['summary'] or 'they need a hand with something.'}\n\n"
        f"Your call: Accept and I'll start on it now and keep you posted. Decline and I'll set it aside, "
        f"and nothing is sent to {ctx['client']}. Or add a note first to steer how I handle it.\n\n"
        "Shall I take it on?"
    )
    markup = _kb([("Accept", f"wi:{token}:yes"), ("Decline", f"wi:{token}:no")], [("Add a note first", f"wi:{token}:add")])
    return {"text": humanize(text), "reply_markup": markup}


def on_intake_staged(pending: dict[str, Any], settings: dict[str, Any] | None = None) -> bool | None:
    """Posture-aware handling of a freshly staged linked intake.

    Returns True/False when handled here, or None to fall back to the legacy card.
    """
    settings = load_settings() if settings is None else settings
    token = str(pending.get("token") or "")
    if not token or pending.get("deduplicated"):
        return None
    level = current_level(settings)
    ctx = _intake_context(token)
    if level == "observe":
        # Quiet: no proactive Telegram about incoming work. It stays in Incoming.
        return False
    set_aside = _intake_set_aside(ctx)
    if level == "own":
        if not source_enabled(ctx["source"], settings):
            audit("own_intake_skipped_source_off", source=ctx["source"], token_hash=_flow_key(token))
            return False
        if set_aside:
            # Ignored project or client: never auto-start, but never go quiet on a waiting client either.
            tension = (f"Heads up: {set_aside}, but {ctx['client']} just sent something new on {ctx['source_label']}"
                       f"{(' for ' + ctx['project']) if ctx.get('project') else ''}, so I haven't started it. "
                       "They may be waiting on you.")
            audit("own_intake_held_set_aside", source=ctx["source"], client=ctx["client"], project=ctx.get("project"),
                  token_hash=_flow_key(token), reason=set_aside, status="held")
            if not (own_channel_choice(settings) == "telegram" and telegram_allowed(settings)):
                # The Telegram card below only reaches the owner when Telegram is on; otherwise say it elsewhere.
                notify_owner(tension + " It's in Incoming when you want to look.", settings, kind="own_tension",
                             source=ctx["source"], client=ctx["client"])
            card = intake_card(token, ctx)
            pending["text"] = humanize(f"{tension}\n\n{card['text']}")
            pending["reply_markup"] = card["reply_markup"]
            return None
        threading.Thread(target=_own_accept, args=(token, ctx, settings), daemon=True,
                         name="initiative-own-intake").start()
        return True
    if level == "operate":
        # Standard: humanized Accept/Decline card. The legacy sender still owns
        # delivery so the Telegram conversations toggle is checked in one place.
        card = intake_card(token, ctx)
        pending["text"] = card["text"]
        if set_aside:
            pending["text"] = humanize(f"Heads up: {set_aside}, but {ctx['client']} is asking for something new.\n\n{card['text']}")
        pending["reply_markup"] = card["reply_markup"]
        return None
    return None


def _own_accept(token: str, ctx: dict[str, Any], settings: dict[str, Any]) -> dict[str, Any]:
    from distr.core.kanban.whatsapp_intake_approval import _execute_ready

    announce_own_start(
        f"{ctx['client']}'s request from {ctx['source_label']}" + (f" for {ctx['project']}" if ctx.get("project") else ""),
        f"{ctx.get('summary') or 'they need a hand with something'}. I'll set up a ticket, open a Development "
        f"thread and run it end to end, then send {ctx['client']} a short update on {ctx['source_label']}.",
        settings, source=ctx["source"], client=ctx["client"],
    )
    result = _execute_ready(token, chat_id=None) or {}
    key = _flow_key("intake", token)
    capacity_blocked = result.get("reason_code") == "ticket_capacity"
    status = "blocked" if capacity_blocked else "running" if result.get("action") == "ready" else "failed"
    save_flow(key, kind="intake", level="own", source=ctx["source"], client=ctx["client"],
              project=ctx.get("project"), ticket_id=result.get("ticket_id"),
              chat_id=result.get("development_chat_id"), run_id=result.get("workflow_run_id"),
              status=status)
    audit("own_intake_accepted", source=ctx["source"], client=ctx["client"], project=ctx.get("project"),
          ticket_id=result.get("ticket_id"), development_chat_id=result.get("development_chat_id"),
          status="blocked" if capacity_blocked else result.get("action"))
    if capacity_blocked:
        notify_owner(result["text"], settings, kind="own_blocked", source=ctx["source"], client=ctx["client"])
    elif result.get("action") != "ready":
        notify_owner(
            f"I'm blocked on {ctx['client']}'s request from {ctx['source_label']}: I couldn't get it started yet. "
            "It's still waiting in Incoming. You can start it from there, or tell me to try again.",
            settings, kind="own_blocked", source=ctx["source"], client=ctx["client"],
        )
    return result


def humanize_intake_result(result: dict[str, Any]) -> dict[str, Any]:
    """Rewrite the legacy Accept/Decline/Add acknowledgement in a human voice."""
    action = str(result.get("action") or "")
    token = str(result.get("token") or "")
    raw_text = str(result.get("text") or "")
    if action == "ready":
        capacity_blocked = result.get("reason_code") == "ticket_capacity"
        if not capacity_blocked and not result.get("workflow_run_id") and not result.get("development_chat_id"):
            return {**result, "text": raw_text or "The ticket was created. Execution has not started.",
                    "reply_markup": None}
        ctx = _intake_context(token) if token else {"client": "the client", "source": "unknown"}
        key = _flow_key("intake", token or result.get("ticket_id"))
        save_flow(key, kind="intake", level="operate", source=ctx.get("source"), client=ctx.get("client"),
                  project=ctx.get("project"), ticket_id=result.get("ticket_id"),
                  chat_id=result.get("development_chat_id"), run_id=result.get("workflow_run_id"),
                  status="blocked" if capacity_blocked else "running")
        if capacity_blocked:
            return {**result, "text": raw_text, "reply_markup": None}
        return {**result, "text": "Great, I'm on it. I've set up the work and started it, and I'll keep you "
                                  "posted here as it moves along.", "reply_markup": None}
    if action == "no":
        return {**result, "text": "No problem, I've set that one aside.", "reply_markup": None}
    if action == "add_prompt":
        return {**result, "text": "Sure, what would you like me to add? Just reply with the note.",
                "reply_markup": None}
    if action == "add":
        out = {**result, "text": "Got it, I've added that note. Tap Accept when you're happy for me to start."}
        if token:
            out["reply_markup"] = intake_card(token)["reply_markup"]
        return out
    if action == "ready_failed":
        return {**result, "text": raw_text or "I couldn't get that started just yet. It's still waiting."}
    if action == "scope_rejected":
        return {**result, "text": raw_text or "The linked project no longer matches. Nothing was started.",
                "reply_markup": None}
    if "already" in raw_text.lower():
        return result
    if "instruction" in raw_text.lower() or "add" in raw_text.lower():
        return {**result, "text": "Sure, what would you like me to add? Just reply with the note."}
    return {**result, "text": humanize(raw_text or "Got it.")}


# ---------------------------------------------------------------------------
# Closing client reply (called from reply_delivery.deliver_ticket_reply)
# ---------------------------------------------------------------------------

def ask_before_client_messages(settings: dict[str, Any] | None = None) -> bool:
    """'Ask before messaging clients or others' (initiative_ask_external_comms). Default on, as in the DB and UI."""
    settings = load_settings() if settings is None else settings
    return _flag(settings, "initiative_ask_external_comms", True)


ASK_FIRST_REASON = "you asked me to check with you before anything is sent to a client"


def _reply_attention(ticket_id: int, target: Any, envelope: dict[str, Any]) -> dict[str, Any]:
    """Is this client or their project set aside? (durable store + projects.agent_ignored)"""
    out: dict[str, Any] = {"project_ignored": False, "client_ignored": None}
    try:
        from distr.core.initiative import attention

        pid = envelope.get("project_id")
        out["project_ignored"] = attention.project_ignored(pid)
        out["client_ignored"] = attention.client_ignored(
            getattr(target, "contact", "") or envelope.get("source_contact"),
            getattr(target, "thread_id", "") or envelope.get("thread_id"), envelope.get("recipient"),
            source=str(getattr(target, "channel", "") or envelope.get("channel") or ""),
        )
    except Exception:
        logger.debug("outcome_flow: attention lookup failed", exc_info=True)
    return out


def _hold_in_telegram(*, level: str, ticket_id: int, shaped: str, source: str, client: str, destination: Any,
                      approval_context: dict | None, settings: dict[str, Any], note: str = "",
                      envelope: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Work-done card with Continue / Check it / Send message to client. None when the card can't be shown."""
    ctx = approval_context or {}
    identity = ("reply", ticket_id, hashlib.sha256(shaped.encode()).hexdigest())
    key = _flow_key(*identity, ctx["run_id"]) if ctx.get("run_id") else _flow_key(*identity)
    # Reuse an existing card, including a scoped card created before the key included the run.
    legacy_key = _flow_key(*identity)
    legacy = get_flow(legacy_key)
    if legacy and legacy.get("approval_context") == ctx:
        key = legacy_key
    flow = save_flow(key, expected_status="", kind="reply", level=level, ticket_id=int(ticket_id), body=shaped, source=source,
                     client=client, destination=destination, chat_id=ctx.get("chat_id"),
                     approval_context=ctx, status="awaiting_decision")
    text = work_done_text(
        client, source, client_body(shaped),
        recipient=recipient_label(client, source, destination, envelope),
        answering=_answering_text(ticket_id, envelope),
    )
    if note:
        text = f"{note}\n\n{text}"
    if flow is not None and not send_telegram(text, reply_markup=work_done_markup(key), settings=settings,
                                               interaction_token=f"{OC_CARD_PREFIX}{key}"):
        save_flow(key, expected_status="awaiting_decision", status="notification_failed")
        return None
    saved = get_flow(key) or {}
    status = saved.get("status")
    if status == "notification_failed":
        return None
    if status == "sent":
        return {"delivered": True, "channel": source}
    if status in {"sending", "unconfirmed"} and not saved.get("delivery_key"):
        return {"delivered": False, "unconfirmed": True, "channel": source}
    return {"delivered": False, "pending_approval": True, "body": shaped,
            "telegram_flow_key": key, "reason": "Waiting for your go-ahead in Telegram before anything is sent."}


def before_client_reply(*, ticket_id: int, shaped: str, envelope: dict[str, Any], target: Any,
                        adapter: Any, force: bool, approval_context: dict | None,
                        settings: dict[str, Any] | None = None, ask_first: bool | None = None) -> dict[str, Any] | None:
    """Posture routing for a ticket's client reply. None = keep the legacy path.

    A result with ``needs_approval_gate`` asks reply_delivery to hold the exact text in
    the approval queue (the reply is never sent automatically).
    """
    if force:
        return None
    settings = load_settings() if settings is None else settings
    if ask_first is None:
        ask_first = ask_before_client_messages(settings)
    level = current_level(settings)
    source = normalize_source(getattr(target, "channel", "") or envelope.get("channel"),
                              (envelope.get("resolved_target") or {}).get("channel") if isinstance(envelope.get("resolved_target"), dict) else None)
    client = _first_name(getattr(target, "contact", "") or envelope.get("source_contact"))
    destination = envelope.get("recipient")
    body_key = _flow_key("reply", ticket_id, hashlib.sha256(client_body(shaped).encode()).hexdigest())
    if level == "own":
        # Telegram and Jira updates obey their Initiative switches: blocked, audited, owner told.
        switched_off = ""
        if source == "telegram" and not telegram_allowed(settings):
            switched_off = "Telegram is switched off in your Initiative settings"
        elif source in {"telegram", "jira"} and not source_enabled(source, settings):
            switched_off = f"{source_label(source)} is switched off in your Initiative settings"
        if switched_off:
            body = client_body(shaped)
            audit("own_client_reply_blocked_setting_off", ticket_id=ticket_id, source=source, destination=destination,
                  client=client, body=body, delivered=False, status="not_sent", reason=switched_off)
            save_flow(body_key, kind="reply", level="own", ticket_id=int(ticket_id), body=body, source=source, client=client,
                      destination=destination, status="blocked")
            notify_owner(f"I finished the work for {client} but didn't send them the update on "
                         f"{source_label(source)}, because {switched_off}. It's waiting for you to look at.",
                         kind="own_blocked", settings=settings)
            return {"delivered": False, "blocked": True, "body": body, "reason": f"Nothing was sent. {switched_off}."}
        if not source_enabled(source, settings):
            # The source switch is off: nothing goes out automatically, and the record says so.
            reason = f"{source_label(source)} is switched off in your Initiative settings"
            body = client_body(shaped)
            audit("own_client_reply_blocked_source_off", ticket_id=ticket_id, source=source, destination=destination,
                  client=client, body=body, delivered=False, status="not_sent", reason=reason)
            save_flow(body_key, kind="reply", level="own", ticket_id=int(ticket_id), body=body, source=source, client=client,
                      destination=destination, status="blocked")
            notify_owner(f"I finished the work for {client} but didn't send them the update on {source_label(source)}, "
                         f"because {reason}. The reply is waiting for you to look at.", kind="own_blocked", settings=settings)
            return {"delivered": False, "blocked": True, "body": body, "reason": f"Nothing was sent. {reason}."}
        attention_state = _reply_attention(ticket_id, target, envelope)
        set_aside = ""
        if attention_state.get("client_ignored"):
            set_aside = f"you asked me not to worry about {attention_state['client_ignored'].get('label') or client}"
        elif attention_state.get("project_ignored"):
            set_aside = "you asked me to set this project aside"
        if ask_first or set_aside:
            why = f"{set_aside[0].upper()}{set_aside[1:]}, so I didn't reply on my own." if set_aside else ""
            if telegram_allowed(settings) and _telegram_manager() is not None:
                held = _hold_in_telegram(level="own", ticket_id=ticket_id, shaped=shaped, source=source, client=client,
                                         destination=destination, approval_context=approval_context, settings=settings,
                                         note=why, envelope=envelope)
                if held is not None:
                    audit("own_client_reply_held_for_approval", ticket_id=ticket_id, source=source, destination=destination,
                          client=client, body=client_body(shaped), delivered=False, status="held",
                          reason=set_aside or ASK_FIRST_REASON, surface="telegram")
                    return held
            audit("own_client_reply_held_for_approval", ticket_id=ticket_id, source=source, destination=destination,
                  client=client, body=client_body(shaped), delivered=False, status="held",
                  reason=set_aside or ASK_FIRST_REASON, surface="approval_queue")
            save_flow(body_key, kind="reply", level="own", ticket_id=int(ticket_id), body=client_body(shaped), source=source,
                      client=client, destination=destination, status="held_for_approval")
            notify_owner(f"I finished the work for {client}. {why + ' ' if why else ''}The update for them on "
                         f"{source_label(source)} is waiting for your OK in the app before anything is sent.",
                         kind="own_held", settings=settings)
            return {"needs_approval_gate": True, "reason": set_aside or ASK_FIRST_REASON, "level": "own"}
        from distr.core.workflow.reply_delivery import _deliver_prepared

        body = client_body(shaped)
        outcome = _deliver_prepared(int(ticket_id), body, envelope, adapter, workflow=approval_context)
        delivered = outcome.get("delivered") is True
        awaiting = outcome.get("delivery_status") == "sending" and outcome.get("delivery_key")
        state = "sent" if delivered else "sending" if awaiting else "unconfirmed" if outcome.get("unconfirmed") else "not_sent"
        audit("own_client_reply_sent" if delivered else "own_client_reply_not_sent", ticket_id=ticket_id, source=source,
              destination=destination, client=client, body=body, delivered=delivered, status=state,
              reason=None if delivered else (outcome.get("reason") or outcome.get("error")))
        save_flow(body_key, kind="reply", level="own",
                  ticket_id=int(ticket_id), body=body, source=source, client=client, destination=destination,
                  status=state if state != "not_sent" else "blocked", delivery_key=outcome.get("delivery_key"))
        if awaiting:
            return outcome
        notify_owner(
            (f"Finished: the work for {client} is done and I've sent them an update on {source_label(source)}:"
             f"\n\n\u201c{_preview(body, 500)}\u201d")
            if delivered else
            f"I finished the work for {client} but I'm blocked on sending them the update on {source_label(source)}. "
            "It's waiting for you to look at.",
            kind="own_finished" if delivered else "own_blocked",
            settings=settings,
        )
        return outcome
    if level == "operate" and telegram_allowed(settings):
        # "Ask before messaging clients" is the single authority. With it off (and
        # no set-aside client/project), ordinary replies go straight through the
        # risk policy below instead of always being held for a Telegram tap.
        attention_state = _reply_attention(ticket_id, target, envelope)
        set_aside = ""
        if attention_state.get("client_ignored"):
            set_aside = f"you asked me not to worry about {attention_state['client_ignored'].get('label') or client}"
        elif attention_state.get("project_ignored"):
            set_aside = "you asked me to set this project aside"
        if ask_first or set_aside:
            why = f"{set_aside[0].upper()}{set_aside[1:]}, so I didn't reply on my own." if set_aside else ""
            held = _hold_in_telegram(level="operate", ticket_id=ticket_id, shaped=shaped, source=source,
                                     client=client, destination=destination, approval_context=approval_context,
                                     settings=settings, note=why, envelope=envelope)
            if held is not None:
                return held
        return None
    return None


def recipient_label(client: str, source: str, destination: Any, envelope: dict[str, Any] | None = None) -> str:
    """Who exactly gets it: the chat or group name, not just a first name."""
    env = envelope or {}
    resolved = env.get("resolved_target") if isinstance(env.get("resolved_target"), dict) else {}
    dest = destination if isinstance(destination, dict) else {}
    name = next((str(v).strip() for v in (
        env.get("conversation_label"), env.get("chat_name"), env.get("group_name"),
        resolved.get("chat_name"), resolved.get("name"), dest.get("chat_name"), dest.get("name"),
    ) if v and str(v).strip() and str(v).strip() != "(No subject)"), "")
    group = _is_group_destination(destination, env)
    # 1:1 chats use the Decisions contact display name, not the raw WhatsApp chat label.
    who = (name or str(client or "the client")) if group else (str(client or "").strip() or "the client")
    kind = "group" if group else "chat"
    return f"{who} ({source_label(source)} {kind})"


def work_done_text(client: str, source: str, body: str, *, recipient: str = "", answering: str = "") -> str:
    """The confirm card: who gets it, what it answers, and the full final text."""
    lines = [f"Ready to send to {recipient or client}:"]
    if answering:
        lines.append(f"Answering: \u201c{_preview(answering, 300)}\u201d")
    lines.append("")
    lines.append(f"\u201c{_preview(body, 3200)}\u201d")
    lines.append("")
    lines.append("Send message to client sends exactly this. Continue if there's more to do, or Check it first.")
    return "\n".join(lines)


def _answering_text(ticket_id: int, envelope: dict[str, Any] | None = None) -> str:
    env = envelope or {}
    for key in ("source_message", "quoted_text", "inbound_text", "client_message"):
        if env.get(key):
            return str(env[key])
    try:
        from distr.core.db import get_session
        from distr.core.db.kanban import KanbanTicket

        with get_session() as db:
            ticket = db.get(KanbanTicket, int(ticket_id)) if ticket_id else None
            return str(getattr(ticket, "title", "") or "")
    except Exception:
        return ""


def confirm_send_markup(key: str) -> dict[str, Any]:
    return _kb([("Yes, send it", f"oc:{key}:confirm"), ("Rework", f"oc:{key}:rework")],
               [("Not yet", f"oc:{key}:cancel")])


def thread_reply_markup(key: str) -> dict[str, Any]:
    return _kb([("Send message to client", f"oc:{key}:send"), ("Rework", f"oc:{key}:rework")],
               [("Not yet", f"oc:{key}:cancel")])



def _supersede_open_thread_replies(chat_id: int, keep_key: str | None = None) -> None:
    """Retire earlier confirm cards for this thread so only the new one stays live."""
    for key, flow in list((_load_state().get("flows") or {}).items()):
        if key == keep_key or not isinstance(flow, dict):
            continue
        if flow.get("kind") != "thread_reply":
            continue
        try:
            if int(flow.get("chat_id") or 0) != int(chat_id):
                continue
        except (TypeError, ValueError):
            continue
        if flow.get("status") in _TERMINAL_FLOW:
            continue
        _supersede_flow(key, flow)


def hold_thread_reply(chat_id: int, draft: dict[str, Any], *, answering: str = "", label: str = "",
                      settings: dict[str, Any] | None = None) -> str | None:
    """Telegram confirm card for a reply drafted in a Development thread.

    Same full-context card as workflow replies: who gets it, what it answers,
    and the exact text. Nothing is sent until "Yes, send it". Returns the key.
    """
    target = draft.get("target") if isinstance(draft.get("target"), dict) else {}
    client = thread_contact_name(target, label) or "the client"
    source = str(target.get("channel") or "")
    body = str(draft.get("text") or "")
    if not draft.get("id") or not body.strip():
        return None
    key = _flow_key("thread_reply", chat_id, draft["id"])
    _supersede_open_thread_replies(int(chat_id), keep_key=key)
    group = _is_group_destination(target)
    flow = save_flow(key, expected_status="", kind="thread_reply", level="operate", ticket_id=0, body=body,
                     source=source, client=client, destination=target, chat_id=int(chat_id),
                     draft_id=str(draft["id"]), answering=answering,
                     source_key=draft.get("source_key"), response_id=draft.get("response_id"),
                     status="awaiting_decision")
    if flow is None:
        return key  # a card for this exact draft already exists
    text = work_done_text(
        client, source, body,
        recipient=recipient_label(client, source, target, {"chat_name": label} if group else {}),
        answering=answering,
    ).replace(" Continue if there's more to do, or Check it first.", "")
    if not send_telegram(text, reply_markup=thread_reply_markup(key), settings=settings,
                         interaction_token=f"{OC_CARD_PREFIX}{key}"):
        save_flow(key, expected_status="awaiting_decision", status="notification_failed")
        return None
    return key


def _handle_thread_reply_action(key: str, flow: dict[str, Any], action: str, status: str,
                                *, telegram_message_id: Any = None,
                                telegram_chat_id: Any = None) -> dict[str, Any]:
    client = flow.get("client") or "the client"
    src = source_label(flow.get("source"))
    body = str(flow.get("body") or "")
    card_chat = telegram_chat_id or flow.get("telegram_chat_id")
    live = {"awaiting_decision", "confirming"}

    def card_reply(text: str, *, reply_markup: dict[str, Any] | None = None,
                   retire_others: bool = True) -> dict[str, Any]:
        token = f"{OC_CARD_PREFIX}{key}" if reply_markup else None
        return _reply_on_card(
            text, message_id=telegram_message_id, chat_id=card_chat, flow=get_flow(key) or flow,
            reply_markup=reply_markup, retire_others=retire_others, interaction_token=token,
        )

    if action == "send":
        if not save_flow(key, expected_status=status, status="confirming"):
            return _handle_flow_action(key, "send", telegram_message_id=telegram_message_id,
                                       telegram_chat_id=telegram_chat_id)
        return card_reply(
            (f"Here's the message I'd send:\n\nTo: {client}\nVia: {src}\n\n\u201c{body}\u201d\n\n"
             f"If you send it, {client} gets exactly this on {src} straight away. Shall I send it?"),
            reply_markup=confirm_send_markup(key),
        )
    if action == "rework":
        return _begin_rework(key, flow, status)
    if action == "cancel":
        try:
            from distr.core.incoming.source_reply import act_on_draft
            act_on_draft(int(flow["chat_id"]), str(flow["draft_id"]), "cancel")
        except Exception:
            logger.warning("Thread reply cancel from Telegram could not close the draft", exc_info=True)
        _supersede_flow(key, flow, status="cancelled")
        return card_reply(CANCELLED_REPLACED_TEXT, retire_others=True)
    if action == "confirm":
        # A Yes tap on a live card sends. Don't bounce the owner back to "look first".
        if status not in live and status != "sending":
            return card_reply(CANCELLED_REPLACED_TEXT)
        if status != "sending" and not save_flow(key, expected_status=status, status="sending"):
            return _handle_flow_action(key, "confirm", telegram_message_id=telegram_message_id,
                                       telegram_chat_id=telegram_chat_id)
        from distr.core.incoming.source_reply import act_on_draft

        try:
            # Exactly the text shown on the card, through the thread's own approval claim.
            result = act_on_draft(int(flow["chat_id"]), str(flow["draft_id"]), "approve", text=body)
        except Exception as exc:
            save_flow(key, expected_status="sending", status="confirming")
            logger.warning("Thread reply send from Telegram failed", exc_info=True)
            return card_reply(_send_failure_text(exc), reply_markup=confirm_send_markup(key))
        sent = str(result.get("status") or "") == "sent" or result.get("already_sent")
        save_flow(key, expected_status="sending", status="sent" if sent else "unconfirmed")
        audit("thread_client_reply_confirmed", chat_id=flow.get("chat_id"), source=flow.get("source"),
              client=client, body=body, delivered=bool(sent), status="sent" if sent else "unconfirmed")
        if sent:
            return card_reply(f"Sent to {client} on {src}.")
        return card_reply("Couldn't send: waiting for WhatsApp to confirm. Check the conversation before trying again.")
    return card_reply("Use Send message to client, Rework, or Not yet on this one.")


def work_done_markup(key: str) -> dict[str, Any]:
    return _kb([("Continue", f"oc:{key}:continue"), ("Check it", f"oc:{key}:check")],
               [("Send message to client", f"oc:{key}:send"), ("Rework", f"oc:{key}:rework")])


def _thread_steer(chat_id: Any, instruction: str) -> bool:
    if not chat_id:
        return False
    from distr.core.initiative.action_handlers import control_development_thread

    control_development_thread({"operation": "steer", "chat_id": int(chat_id), "instruction": instruction,
                                "request_uid": f"initiative-flow-{_flow_key(chat_id, instruction, time.time())}"})
    return True


def _work_status(ticket_id: Any) -> str:
    try:
        from distr.core.db import get_session
        from distr.core.db.kanban import KanbanLane, KanbanTicket
        from distr.core.db.workflow import AutoWorkflowRun

        with get_session() as db:
            ticket = db.get(KanbanTicket, int(ticket_id))
            lane = db.get(KanbanLane, ticket.lane_id) if ticket and ticket.lane_id else None
            run = (db.query(AutoWorkflowRun).filter(AutoWorkflowRun.ticket_id == int(ticket_id))
                   .order_by(AutoWorkflowRun.id.desc()).first())
            title = humanize(ticket.title) if ticket else "this piece of work"
            lane_name = (lane.name if lane else "").strip()
            run_status = (run.status if run else "") or ""
    except Exception:
        return "I couldn't pull up the latest status just now, sorry. I'll try again shortly."
    phrase = {
        "completed": "has finished running",
        "running": "is still being worked on",
        "waiting": "is waiting on something",
        "failed": "ran into a problem and stopped",
        "cancelled": "was stopped",
    }.get(run_status.lower(), "is in progress")
    where = f" and it's sitting in {lane_name}" if lane_name else ""
    return f"Here's where things stand: \u201c{title}\u201d {phrase}{where}."


# ---------------------------------------------------------------------------
# Incoming proposals on demand (works in every posture, incl. Quiet)
# ---------------------------------------------------------------------------

_PROPOSALS_RE = re.compile(
    r"^\s*/proposals\b|"
    r"\b(update|list|show|summary|overview|rundown)\b.{0,40}\b(proposals?|incoming)\b|"
    r"\b(proposals?)\b.{0,30}\b(come in|came in|incoming|pending|waiting)\b|"
    r"\bwhat(?:'s| is| has)?\b.{0,20}\b(in incoming|come in)\b|"
    r"^\s*(?:are\s+there\s+)?any\s+(?:new\s+)?proposals?\b",
    re.I,
)
_RECOMMEND_RE = re.compile(
    r"^\s*/(recommendations|outstanding|status)\b|"
    r"\b(what'?s|what is)\b.{0,20}\b(outstanding|left to do|still open)\b|"
    r"\b(project|projects)\b.{0,20}\b(update|status|rundown|recommendations)\b",
    re.I,
)
_NOT_DONE_RE = re.compile(
    r"\b(not done|isn'?t done|not finished|isn'?t finished|not working|doesn'?t work|still (?:broken|missing|wrong)|"
    r"you missed|missed (?:a|the)|still need|it'?s broken|not fixed|isn'?t fixed)\b",
    re.I,
)


def is_proposals_request(text: str) -> bool:
    raw = str(text or "")
    if re.match(r"^\s*(create\s+(?:a\s+)?ticket|run|queue|dismiss|send)\s+(all|\d+)\s*$", raw, re.I):
        return False  # Tensology numbered decisions keep their handler.
    if re.search(r"\b(draft|drafts|approval|approvals)\b", raw, re.I) and not re.search(r"proposal", raw, re.I):
        return False  # Initiative draft read-outs keep their handler.
    return bool(_PROPOSALS_RE.search(raw))


def _proposal_key_hash(proposal: dict[str, Any]) -> str:
    from distr.core.incoming.proposals import _proposal_handoff_key, proposal_review_snapshot

    snapshot = json.dumps([_proposal_handoff_key(proposal), proposal_review_snapshot(proposal)],
                          sort_keys=True, default=str)
    return hashlib.sha256(snapshot.encode()).hexdigest()[:16]


def _pending_proposals(limit: int = 10) -> list[dict[str, Any]]:
    from distr.core.incoming.proposals import list_incoming_proposals

    payload = list_incoming_proposals(limit=50) or {}
    rows = [p for p in payload.get("proposals") or [] if isinstance(p, dict)]
    ignored = ignored_project_names()
    rows = [p for p in rows if str(p.get("project_name") or "").strip().lower() not in ignored]
    return rows[:limit]


_WHATSAPP_RE = re.compile(r"\bwhats\s?app\b", re.I)
_CHECK_RE = re.compile(
    r"\b(check|look|see|overview|update|review|summar\w*|anything|what|which|new|status|linked|proposals?)\b|"
    r"\b(came|come) in\b|\bgoing on\b",
    re.I,
)
_OUTBOUND_RE = re.compile(
    r"\b(send|reply|respond|draft|write|forward|notify)\b|\b(?:tell|ask)\s+(?!me\b|us\b)\w|"
    r"\b(?:and|then)\s+message\b|\blet\s+(?!me\b|us\b)\w.{0,40}\bknow\b",
    re.I,
)


def is_whatsapp_check_request(text: str) -> bool:
    """Asked to check or look at WhatsApp (not to send or reply there)."""
    raw = str(text or "")
    if not _WHATSAPP_RE.search(raw) or _OUTBOUND_RE.search(raw):
        return False
    return bool(_CHECK_RE.search(raw))


def _clock(ts: int) -> str:
    when = datetime.fromtimestamp(int(ts))
    return when.strftime("%H:%M") if when.date() == datetime.now().date() else when.strftime("%d %b %H:%M")




# Load split domain modules into the package namespace so tracebacks point to
# each submodule file while preserving shared private helpers and test patches.
_PKG_DIR = Path(__file__).resolve().parent
for _sub_name in ("observations.py", "recommendations.py", "actions.py"):
    _sub_path = _PKG_DIR / _sub_name
    exec(compile(_sub_path.read_text(encoding="utf-8"), str(_sub_path), "exec"), globals())

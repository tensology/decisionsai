"""Telegram text handling, rework instructions, and flow actions."""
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


def handle_telegram_text(text: str, *, chat_id: Any = None,
                         telegram_message_id: Any = None) -> dict[str, Any] | None:
    """Route Telegram text/callbacks for outcome flows. None = not ours."""
    raw = str(text or "").strip()
    if not raw:
        return None
    if chat_id is not None:
        # The paired private chat only (callers pass chat_id for private messages).
        # Bookkeeping only; it no longer picks a channel. Old open channel questions can still be closed.
        try:
            from distr.core.initiative import channel_select

            channel_select.record_telegram_user_activity()
            ask = _ASK_CALLBACK_RE.match(raw)
            if ask:
                return {"text": channel_select.answer(ask.group(1), ask.group(2))["text"]}
            if channel_select.waiting_for_answer():
                choice = channel_select.parse_answer(raw, asked_on="telegram")
                if choice:
                    return {"text": channel_select.answer(None, choice)["text"]}
        except Exception:
            logger.warning("outcome_flow: channel answer handling failed", exc_info=True)
    callback = _CALLBACK_RE.match(raw)
    if callback:
        kind, key, action = callback.groups()
        if kind == "ip":
            result = decide_proposal(key, action, chat_id=chat_id)
            return {**result, **_reply_on_card(result["text"], message_id=telegram_message_id, chat_id=chat_id)}
        if kind == "pw":  # a Pi write proposal from chat (pi_write_proposals)
            from distr.core.incoming.telegram_updates import _recipient_id

            if chat_id is not None and _recipient_id(chat_id) is None:
                return {"text": "Review the proposal in your paired private Telegram chat. Nothing changed."}
            from distr.core.initiative.pi_write_proposals import decide

            result = decide(key, action, telegram_message_id=telegram_message_id, telegram_chat_id=chat_id)
            if result.get("suppress"):
                return result
            from distr.core.initiative.pi_write_proposals import get

            rec = (get(int(key)) or {}) if str(key).isdigit() else {}
            return {**result, **_reply_on_card(result["text"],
                                              message_id=telegram_message_id or rec.get("telegram_message_id"),
                                              chat_id=chat_id or rec.get("telegram_chat_id"))}
        result = _handle_flow_action(key, action, telegram_message_id=telegram_message_id, telegram_chat_id=chat_id)
        if result.get("suppress"):
            return result
        return {**result, **_reply_on_card(result["text"], message_id=telegram_message_id, chat_id=chat_id,
                                          flow=get_flow(key), reply_markup=result.get("reply_markup"),
                                          interaction_token=result.get("interaction_token"))}
    claimed = handle_pending_rework(raw, chat_id=chat_id, telegram_message_id=telegram_message_id, source="text")
    if claimed:
        return claimed
    # Only button presses: plain "yes"/"no" stay with their existing handlers.
    if raw.lower().startswith("wi:"):
        try:
            from distr.core.kanban.whatsapp_intake_approval import handle_telegram_reply

            result = handle_telegram_reply(raw, chat_id=chat_id)
        except Exception:
            logger.warning("outcome_flow: intake reply failed", exc_info=True)
            return None
        if result:
            token = raw.split(":")[1]
            key = _flow_key("intake", token)
            if telegram_message_id:
                record_card_message(key, telegram_message_id, chat_id)
            result = humanize_intake_result(result)
            return {**result, **_reply_on_card(result["text"], message_id=telegram_message_id,
                                              chat_id=chat_id, flow=get_flow(key),
                                              reply_markup=result.get("reply_markup"))}
        return None
    if is_whatsapp_check_request(raw):
        return whatsapp_overview()
    if is_proposals_request(raw):
        out = proposals_overview()
        if not raw.startswith("/"):
            out["ack"] = "Okay, checking Incoming now."
        return out
    if _RECOMMEND_RE.search(raw):
        return {"text": project_report()}
    if _NOT_DONE_RE.search(raw):
        open_flow = latest_open_flow()
        if open_flow and not _names_other_work(raw, open_flow[1]):
            key, flow = open_flow
            try:
                _thread_steer(flow.get("chat_id"), f"The user says this isn't done yet: {raw}\nPlease keep going until it is.")
            except Exception:
                logger.warning("outcome_flow: not-done steer failed", exc_info=True)
                return {"text": "I couldn't pass that back to the work just now. Mind trying again in a moment?"}
            save_flow(key, status="continuing", last_feedback=raw)
            audit("not_done_feedback_routed", ticket_id=flow.get("ticket_id"), feedback=raw)
            return {"text": "Thanks for flagging that. I've passed it back and it's being worked on again. "
                            "I'll let you know when it's sorted."}
    return None


def _chat_project_id(chat_id: Any) -> int | None:
    from distr.core.db import Chat, get_session

    with get_session() as db:
        row = db.get(Chat, int(chat_id)) if str(chat_id or "").isdigit() else None
        return int(row.project_id) if row is not None and row.project_id is not None else None


def _names_other_work(text: str, flow: dict[str, Any]) -> bool:
    """'X is still broken' about another ticket or project must not steer the latest flow."""
    tickets = {int(n) for n in re.findall(r"\b(?:ticket|task)\s*#?\s*(\d+)\b", text, re.I)}
    if tickets and tickets != {int(flow.get("ticket_id") or 0)}:
        return True
    from distr.core.work_intake.service import projects_named_in

    named = {pid for pid, _name in projects_named_in(text)}
    if not named:
        return False
    try:
        return _chat_project_id(flow.get("chat_id")) not in named
    except Exception:
        logger.warning("outcome_flow: flow project lookup failed", exc_info=True)
        return True


def _begin_rework(key: str, flow: dict[str, Any], status: str) -> dict[str, Any]:
    if status in _TERMINAL_FLOW:
        if status == "sent":
            return {"text": f"That message already went out to {flow.get('client') or 'the client'}."}
        if status in {"sending", "unconfirmed"}:
            return {"text": "The send was not confirmed. Check the original conversation before sending another reply."}
        return {"text": CANCELLED_REPLACED_TEXT}
    if status == "awaiting_rework":
        return {"text": REWORK_PROMPT, "reply_markup": FORCE_REPLY}
    if not save_flow(key, expected_status=status, status="awaiting_rework"):
        return _handle_flow_action(key, "rework")
    _edit_flow_cards(
        key, get_flow(key) or flow,
        text=(f"Reworking the message to {flow.get('client') or 'the client'}. Say what to change.\n\n"
              f"\u201c{flow.get('body') or ''}\u201d"),
    )
    return {"text": REWORK_PROMPT, "reply_markup": FORCE_REPLY, "interaction_token": f"{OC_CARD_PREFIX}{key}"}


def apply_rework_instruction(key: str, flow: dict[str, Any], instruction: str, *,
                             dictated: str = "", newer_inbound: list[str] | None = None) -> dict[str, Any]:
    """Redraft the held client reply and send a fresh confirm card. Never sends to the client."""
    if flow.get("status") != "awaiting_rework":
        return {"text": "That draft is no longer waiting for a change. Nothing was sent."}
    from distr.core.incoming.client_reply_rework import compose_rework_text

    body = str(flow.get("body") or "")
    try:
        new_text = compose_rework_text(
            body, f"say: {dictated}" if dictated else instruction,
            client=str(flow.get("client") or ""), newer_inbound=newer_inbound,
        )
    except Exception as exc:
        logger.warning("Client reply rework failed", exc_info=True)
        return {"text": f"I couldn't rework that just now: {str(exc)[:200]}. Tell me what to change."}
    if flow.get("kind") == "thread_reply":
        try:
            from distr.core.incoming.source_reply import create_draft, _decode_reply
            from distr.core.db import SourceReplyDraft, get_session

            draft = {}
            try:
                with get_session() as db:
                    row = db.get(SourceReplyDraft, str(flow["draft_id"]))
                    draft = _decode_reply(row) if row is not None else {}
            except Exception:
                logger.debug("Thread reply rework could not load the stored draft", exc_info=True)
            source_key = (draft or {}).get("source_key") or flow.get("source_key")
            response_id = (draft or {}).get("response_id") or flow.get("response_id")
            if not source_key or response_id is None:
                raise ValueError("The previous draft is no longer available to rewrite.")
            created = create_draft(
                int(flow["chat_id"]), response_id, source_key,
                previous=body, instruction=instruction, replaces=str(flow["draft_id"]),
                preset_text=new_text,
            )
        except Exception as exc:
            logger.warning("Thread reply rework could not create a new draft", exc_info=True)
            return {"text": f"I couldn't rework that just now: {str(exc)[:200]}. Tell me what to change."}
        _supersede_flow(key, flow)
        if not created or not created.get("id"):
            return {"text": "I couldn't open a new confirm card. Tell me what to change."}
        return {"suppress": True}
    held = _hold_in_telegram(
        level=str(flow.get("level") or "operate"), ticket_id=int(flow.get("ticket_id") or 0),
        shaped=new_text, source=str(flow.get("source") or ""), client=str(flow.get("client") or "the client"),
        destination=flow.get("destination"), approval_context=flow.get("approval_context") or {},
        settings=load_settings(),
    )
    if not held or not held.get("pending_approval"):
        return {"text": "I couldn't open a new confirm card. Tell me what to change."}
    _supersede_flow(key, flow)
    return {"suppress": True}


_CALLBACKISH = re.compile(r"^(?:oc|ip|ac|wf|wi|wa|wv|wd|tns):\S+$")
_SEEN_CAP = 40
_SEEN_TTL_S = 3600


def _seen_message(token: str) -> str:
    """'handled' or 'released' if this message was already decided, else ''."""
    entry = ((_load_state().get("rework_seen") or {}).get(token) or {})
    return str(entry.get("kind") or "") if time.time() - float(entry.get("ts", 0)) < _SEEN_TTL_S else ""


def _mark_message(token: str, kind: str) -> None:
    """Remember the decision across a restart and after the flow it belonged to is gone."""
    with _LOCK:
        state = _load_state()
        now = time.time()
        seen = {t: e for t, e in (state.get("rework_seen") or {}).items()
                if isinstance(e, dict) and now - float(e.get("ts", 0)) < _SEEN_TTL_S}
        seen[token] = {"kind": kind, "ts": now}
        state["rework_seen"] = dict(sorted(seen.items(), key=lambda kv: kv[1]["ts"])[-_SEEN_CAP:])
        _save_state(state)


def _run_in_background(fn) -> None:
    """Run ``fn`` off the UI thread. Tests replace this to run inline."""
    threading.Thread(target=fn, name="telegram-rework", daemon=True).start()


def newer_client_messages(flow: dict[str, Any], limit: int = 3) -> list[str]:
    """What the client said in the same thread after the message this draft answers.

    A reply to a newer client message must not be mistaken for an edit to an older draft.
    """
    dest = flow.get("destination") if isinstance(flow.get("destination"), dict) else {}
    jid = str(dest.get("jid") or "")
    if not jid or flow.get("source") != "whatsapp":
        return []
    try:
        from distr.core.db import WhatsAppMessage, get_session

        with get_session() as db:
            base = 0
            for mid in dest.get("source_message_ids") or []:
                row = db.query(WhatsAppMessage).filter(WhatsAppMessage.message_id == str(mid)).first()
                if row is not None and row.whatsapp_timestamp:
                    base = max(base, int(row.whatsapp_timestamp))
            if not base:
                return []
            rows = (db.query(WhatsAppMessage)
                    .filter(WhatsAppMessage.jid == jid, WhatsAppMessage.from_me.is_(False),
                            WhatsAppMessage.whatsapp_timestamp > base)
                    .order_by(WhatsAppMessage.whatsapp_timestamp.asc()).limit(limit).all())
            return [f"{r.sender_push_name or 'Client'}: {str(r.text or r.caption or '').strip()[:300]}"
                    for r in rows if str(r.text or r.caption or "").strip()]
    except Exception:
        logger.debug("outcome_flow: newer client messages unavailable", exc_info=True)
        return []


def _classify_rework(raw: str, flow: dict[str, Any], newer: list[str]) -> dict[str, str]:
    from distr.core.incoming.telegram_reply_intent import classify_rework_reply

    other = False
    try:
        other = _names_other_work(raw, flow)
    except Exception:
        logger.debug("outcome_flow: other-work check failed", exc_info=True)
    return classify_rework_reply(
        raw, draft=str(flow.get("body") or ""), client=str(flow.get("client") or ""),
        answering=str(flow.get("answering") or ""), newer_inbound=newer, other_work=other,
    )


def handle_pending_rework(text: str, *, chat_id: Any = None, telegram_message_id: Any = None,
                          source: str = "text") -> dict[str, Any] | None:
    """Claim a typed or spoken message that may answer "What should I change?".

    Returns None when nothing is waiting, the message is a button/callback, or it was
    already released as unrelated. Otherwise the work moves to a background thread, because
    a model call on the UI thread froze the app for up to a minute and dropped the relay
    link (the 11:17 stall on 28 Nov), and this returns {"suppress": True} at once.
    """
    raw = str(text or "").strip()
    if not raw or chat_id is None or _CALLBACKISH.match(raw):
        return None
    token = str(telegram_message_id or "") or hashlib.sha256(raw.encode()).hexdigest()[:16]
    seen = _seen_message(token)
    if seen:
        return {"suppress": True}  # the same message delivered twice; the first copy was already acted on
    pending = latest_awaiting_rework()
    if not pending:
        return None
    key, flow = pending
    _mark_message(token, "handled")
    manager = _telegram_manager()
    try:
        if manager is not None and hasattr(manager, "_start_typing_loop"):
            manager._start_typing_loop("typing")
    except Exception:
        logger.debug("outcome_flow: typing indicator failed", exc_info=True)
    _run_in_background(lambda: _process_rework_reply(key, raw, token, chat_id, source))
    return {"suppress": True}


def _tell_owner(text: str, **kwargs: Any) -> None:
    send_telegram(text, **kwargs)
    manager = _telegram_manager()
    try:
        if manager is not None and hasattr(manager, "_stop_typing_loop"):
            manager._stop_typing_loop()
    except Exception:
        logger.debug("outcome_flow: stop typing failed", exc_info=True)


def _release_to_normal_routing(key: str, raw: str, token: str, chat_id: Any, source: str) -> None:
    """The message is not about the draft: leave the draft waiting and hand the words on."""
    _mark_message(token, "released")
    try:
        from distr.core.tensology_client import handle_proposal_decision_reply

        reply = handle_proposal_decision_reply(raw, source="telegram", telegram_chat_id=chat_id)
        if reply:
            _tell_owner(reply)
            return
    except Exception:
        logger.debug("outcome_flow: proposal reply check failed", exc_info=True)
    try:
        from distr.core.integrations.bus import get_integration_message_bus

        get_integration_message_bus().deliver_telegram_user_input(
            text=raw, image_path=None, telegram_chat_id=int(chat_id) if str(chat_id).lstrip("-").isdigit() else None,
            speak=None, input_type="voice" if source == "voice" else "text",
        )
    except Exception:
        logger.warning("outcome_flow: could not hand an unrelated message on", exc_info=True)
        _tell_owner("That didn't read as a change to the draft, so I left the draft as it is. "
                   "I couldn't pass your message on. Please send it again.")


def _process_rework_reply(key: str, raw: str, token: str, chat_id: Any, source: str) -> None:
    """Interpret the owner's reply to Rework, then act. Runs off the UI thread. Never sends to a client."""
    try:
        flow = get_flow(key) or {}
        if flow.get("status") != "awaiting_rework":
            _tell_owner("That draft already changed. Tap Rework on the newest card, then tell me what to change.")
            return
        newer = newer_client_messages(flow)
        verdict = _classify_rework(raw, flow, newer)
        intent = verdict.get("intent") or "unclear"
        audit("rework_reply_interpreted", ticket_id=flow.get("ticket_id"), chat_id=flow.get("chat_id"),
              source_channel=source, heard=raw, intent=intent, instruction=verdict.get("instruction"),
              model=verdict.get("model"), newer_client_messages=newer, status=intent)
        if intent == "other_topic":
            _release_to_normal_routing(key, raw, token, chat_id, source)
            return
        if intent == "cancel":
            _handle_flow_action(key, "cancel")
            _tell_owner("Okay. I've cancelled that draft and nothing was sent.")
            return
        if intent == "send":
            _tell_owner("I don't send from a message. Tap Send message to client on the card when it reads right.")
            return
        if intent == "unclear":
            _tell_owner(verdict.get("question") or "Is that a change to this draft, or something else? "
                       "Tell me what to change.")
            return
        result = apply_rework_instruction(
            key, flow, verdict.get("instruction") or raw,
            dictated=verdict.get("message") if intent == "dictated_message" else "",
            newer_inbound=newer,
        )
        if result.get("suppress"):
            manager = _telegram_manager()
            if manager is not None and hasattr(manager, "_stop_typing_loop"):
                manager._stop_typing_loop()
        elif result.get("text"):
            _tell_owner(result["text"], reply_markup=result.get("reply_markup"))
    except Exception:
        logger.warning("outcome_flow: rework reply failed", exc_info=True)
        _tell_owner("I couldn't rework that just now. Nothing was sent. Tell me what to change again.")


def _handle_client_issue_action(key: str, flow: dict[str, Any], action: str, status: str, *,
                                telegram_message_id: Any = None, telegram_chat_id: Any = None) -> dict[str, Any]:
    """Taps on a client-issue card raised by the mail watch. Nothing here contacts the client."""
    chat = telegram_chat_id or flow.get("telegram_chat_id")

    def reply(text: str) -> dict[str, Any]:
        return _reply_on_card(text, message_id=telegram_message_id, chat_id=chat, flow=flow)

    if status in {"started", "starting", "dismissed"}:
        return reply("Already started." if status != "dismissed" else "Set aside. Nothing was sent.")
    if status == "ticket_created":
        return reply(f"Ticket #{flow.get('ticket_id')} is already on the board. Check its run status there.")
    if action == "cancel":
        save_flow(key, expected_status=status, status="dismissed")
        audit("client_issue_dismissed", message_id=flow.get("message_id"), status="dismissed")
        return reply("Set aside. Nothing was sent.")
    if action != "start":
        return reply("Use Start the fix or Not now on this one.")
    if not save_flow(key, expected_status=status, status="starting"):
        return _handle_flow_action(key, action, telegram_message_id=telegram_message_id, telegram_chat_id=telegram_chat_id)
    try:
        from distr.core.initiative.client_mail_watch import start_fix

        result = start_fix(flow)
    except Exception:
        logger.warning("client issue fix could not start", exc_info=True)
        save_flow(key, expected_status="starting", status=status)
        return reply("I couldn't open the ticket just now. The card is still here, tap Start the fix to try again.")
    ticket_id = result.get("ticket_id")
    started = result.get("status") != "failed" and bool(
        result.get("run_id") or result.get("development_chat_id")
    )
    saved_status = "started" if started else "ticket_created" if ticket_id else status
    save_flow(key, expected_status="starting", status=saved_status, ticket_id=ticket_id)
    if started:
        audit("client_issue_started", message_id=flow.get("message_id"), ticket_id=ticket_id,
              run_id=result.get("run_id"), chat_id=result.get("development_chat_id"), status="started")
        return reply("On it. I've opened a ticket and started on the fix. Nothing has gone to the client.")
    if ticket_id:
        audit("client_issue_ticket_created", message_id=flow.get("message_id"), ticket_id=ticket_id,
              status=result.get("status"))
        return reply(f"Ticket #{ticket_id} is on the board. I couldn't confirm that the work started. "
                     "Nothing has gone to the client.")
    audit("client_issue_start_needs_info", message_id=flow.get("message_id"), status=result.get("status"))
    ask = humanize(result.get("response_text") or "", max_len=300)
    return reply(ask or "I need to know which project this belongs to before I can start.")


def _handle_flow_action(key: str, action: str, *, telegram_message_id: Any = None,
                        telegram_chat_id: Any = None) -> dict[str, Any]:
    if telegram_message_id:
        record_card_message(key, telegram_message_id, telegram_chat_id)
    flow = get_flow(key)
    if not flow:
        return _reply_on_card(
            CANCELLED_REPLACED_TEXT,
            message_id=telegram_message_id,
            chat_id=telegram_chat_id,
            flow=None,
            retire_others=False,
        )
    client = flow.get("client") or "the client"
    src = source_label(flow.get("source"))
    status = flow.get("status")
    if status in {"superseded", "cancelled"}:
        return _reply_on_card(
            CANCELLED_REPLACED_TEXT,
            message_id=telegram_message_id,
            chat_id=telegram_chat_id or flow.get("telegram_chat_id"),
            flow=flow,
        )
    if flow.get("kind") == "client_issue":
        return _handle_client_issue_action(key, flow, action, status, telegram_message_id=telegram_message_id,
                                           telegram_chat_id=telegram_chat_id)
    if status == "awaiting_rework" and action not in {"rework"}:
        if action in {"confirm", "send"}:
            return _reply_on_card(
                "Couldn't send: waiting for what to change.",
                message_id=telegram_message_id,
                chat_id=telegram_chat_id or flow.get("telegram_chat_id"),
                flow=flow,
            )
    if status in {"sending", "unconfirmed"} and flow.get("delivery_key"):
        from distr.core.db import get_session
        from distr.core.db.workflow import AutoWorkflowRun
        from distr.core.workflow.telegram_reply_receipts import run_status

        context = flow.get("approval_context") or {}
        with get_session() as db:
            run = db.get(AutoWorkflowRun, context.get("run_id")) if context.get("run_id") else None
            if run and run.ticket_id == flow.get("ticket_id"):
                status = run_status(db, run, flow["delivery_key"]) or status
        if status == "sending":
            return {"text": "Waiting for Telegram to confirm the closing reply."}
        if status == "not_sent":
            return {"text": "Nothing was sent. Open the workflow and review the current recipient before sending."}
    if status == "sent":
        return _reply_on_card(
            f"Sent to {client} on {src}.",
            message_id=telegram_message_id,
            chat_id=telegram_chat_id or flow.get("telegram_chat_id"),
            flow=flow,
        )
    if status in {"sending", "unconfirmed"}:
        return {"text": f"The send to {client} on {src} was not confirmed. Check the original conversation before sending another reply."}
    if flow.get("kind") == "thread_reply":
        return _handle_thread_reply_action(key, flow, action, status, telegram_message_id=telegram_message_id, telegram_chat_id=telegram_chat_id)
    if action == "continue":
        try:
            _thread_steer(flow.get("chat_id"), "Please continue with any remaining work on this ticket.")
        except Exception:
            return {"text": "I couldn't nudge the work along just now. Try again in a moment."}
        save_flow(key, expected_status=status, status="continuing")
        return {"text": "On it, I've asked it to keep going. I'll check back in when there's more to share."}
    if action == "check":
        if not save_flow(key, expected_status=status, status="checking"):
            return _handle_flow_action(key, "check")
        return {"text": _work_status(flow.get("ticket_id")), "reply_markup": work_done_markup(key)}
    if action == "send":
        if not save_flow(key, expected_status=status, status="confirming"):
            return _handle_flow_action(key, "send")
        text = (
            f"Here's the message I'd send:\n\nTo: {client}\nVia: {src}\n\n"
            f"\u201c{client_body(flow.get('body'))}\u201d\n\nIf you send it, {client} gets exactly this on {src} straight away. "
            "Shall I send it?"
        )
        return {"text": text, "reply_markup": confirm_send_markup(key),
                "interaction_token": f"{OC_CARD_PREFIX}{key}"}
    if action == "rework":
        return _begin_rework(key, flow, status)
    if action == "cancel":
        if not save_flow(key, expected_status=status, status="awaiting_decision"):
            return _handle_flow_action(key, "cancel")
        return {"text": "No worries, I'll hold off. Nothing has been sent.", "reply_markup": work_done_markup(key)}
    if action == "confirm":
        if status != "confirming":
            return {"text": "Let's look at the message first. Tap Send message to client to see it."}
        if not save_flow(key, expected_status="confirming", status="sending"):
            return _handle_flow_action(key, "confirm")
        from distr.core.workflow.reply_delivery import deliver_ticket_reply

        ctx = flow.get("approval_context") or None
        # Exactly the text shown in the overview above.
        try:
            outcome = deliver_ticket_reply(int(flow["ticket_id"]), client_body(flow.get("body")), force=True,
                                           approval_context=ctx if ctx and ctx.get("chat_id") else None)
        except Exception:
            logger.warning("Telegram closing reply outcome unavailable", exc_info=True)
            outcome = {"unconfirmed": True}
        delivered = outcome.get("delivered") is True or (
            outcome.get("receipt_matches") is True and outcome.get("delivery_status") == "sent"
        )
        awaiting = outcome.get("delivery_status") == "sending" and outcome.get("delivery_key")
        uncertain = outcome.get("unconfirmed") is True or outcome.get("delivery_status") == "scope_conflict"
        result_status = "sent" if delivered else "sending" if awaiting else "unconfirmed" if uncertain else "send_failed"
        audit("operate_client_reply_confirmed", ticket_id=flow.get("ticket_id"), source=flow.get("source"),
              destination=flow.get("destination"), client=client, body=outcome.get("body") or flow.get("body"),
              delivered=delivered, status="not_sent" if result_status == "send_failed" else result_status)
        save_flow(key, expected_status="sending", status=result_status, delivery_key=outcome.get("delivery_key"))
        if awaiting:
            return {"text": "Waiting for Telegram to confirm the closing reply."}
        if delivered:
            return {"text": f"Sent. {client} has the update on {src}."}
        if uncertain:
            return _handle_flow_action(key, "confirm")
        return {"text": f"I couldn't send that to {client} on {src} just now, so nothing went out. "
                        "You can try again from here.", "reply_markup": work_done_markup(key)}
    return {"text": "I'm not sure what to do with that one."}

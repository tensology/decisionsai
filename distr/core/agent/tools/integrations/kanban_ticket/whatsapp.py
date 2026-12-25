"""WhatsAppKanbanMixin methods for KanbanTicketTool."""
import html
import json
import logging
import os
import re
import shutil
import unicodedata
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional

from distr.core.agent.ticket_intent import (
    draft_ticket_from_request,
    format_skill_recommendations_markdown,
    is_weak_ticket_title,
    recommend_skills_for_ticket,
)
from distr.core.agent.tool_voice_format import voice_then_reference
from distr.core.db.orm_compat import orm_get_by_id
from distr.core.integrations.whatsapp.paths import resolve_whatsapp_media_disk_path
from distr.core.kanban.lifecycle import DELIVERY_LANES, ensure_delivery_lanes
from distr.core.kanban.ticket_policy import (
    infer_ticket_complexity,
    normalize_source_provider,
    normalize_ticket_complexity,
    resolve_ticket_complexity,
)

from ._runtime import kt as _kt
from .helpers import (
    AWAITING_APPROVAL_MARK,
    WHATSAPP_WORK_KEYWORDS,
    _LANE_ALIASES,
    _MOVE_TICKET_TEXT_RE,
    _append_recommended_skills,
    _find_existing_export_for_ticket,
    _human_acceptance_required,
    _plain_desc_for_ticket_export,
    _read_yaml_frontmatter_field,
    _sanitize_ticket_title,
    _yaml_scalar,
    missing_move_ticket_params_error,
    parse_move_ticket_instruction,
    resolve_lane_on_board,
)

logger = logging.getLogger("distr.core.agent.tools.integrations.kanban_ticket")


class WhatsAppKanbanMixin:
    def _get_whatsapp_manager(self):
        try:
            from PySide6.QtWidgets import QApplication
            app = QApplication.instance()
            return getattr(app, "whatsapp_manager", None) if app else None
        except Exception:
            return None

    @staticmethod
    def _jid_from_phone(jid_phone: str) -> str:
        raw = (jid_phone or "").strip()
        if not raw:
            return ""
        if "@" in raw:
            return raw
        if "-" in raw:
            return f"{raw}@g.us"
        return f"{raw}@s.whatsapp.net"

    def _action_whatsapp_sync(self) -> str:
        from distr.core.kanban.whatsapp_relay_sync import (
            is_whatsapp_account_connected,
            sync_whatsapp_from_relay,
        )

        if not is_whatsapp_account_connected():
            return voice_then_reference(
                "WhatsApp is not connected in Settings.",
                "Link WhatsApp under Settings > Advanced before syncing messages.",
            )
        try:
            logger.info("Agent whatsapp_sync: starting relay pull")
            # Match the kanban web sync button: import only, no per-message relay ACK.
            result = sync_whatsapp_from_relay(mark_processed=False) or {}
            logger.info("Agent whatsapp_sync: finished %s", result)
            synced = int(result.get("synced") or 0)
            total = int(result.get("total") or 0)
            warning = str(result.get("warning") or "").strip()
            relay_ok = result.get("relay_link_ok", True)
            if result.get("error"):
                return voice_then_reference(
                    "WhatsApp sync did not complete cleanly.",
                    f"WhatsApp sync error: {result.get('error')}",
                )
            if warning and not relay_ok:
                if synced > 0:
                    return voice_then_reference(
                        f"Synced {synced} older message{'s' if synced != 1 else ''}, "
                        "but WhatsApp on the server is not linked. Re-link in Settings.",
                        f"WhatsApp sync: synced={synced}, relay_total={total}. {warning}",
                    )
                return voice_then_reference(
                    "WhatsApp on the server is not linked. Scan the QR code in Settings to reconnect.",
                    warning,
                )
            return voice_then_reference(
                f"WhatsApp sync finished. I pulled in {synced} new message{'s' if synced != 1 else ''}.",
                f"WhatsApp sync result: synced={synced}, relay_total={total}",
            )
        except Exception as e:
            logger.error("WhatsApp sync via tool failed: %s", e, exc_info=True)
            return voice_then_reference(
                "WhatsApp sync failed.",
                f"Failed to sync WhatsApp messages: {e}",
            )

    @staticmethod
    def _whatsapp_text_for_scoring(msg) -> str:
        return (msg.text or msg.caption or (f"[{msg.media_type} message]" if msg.media_type else "") or "").strip()

    @staticmethod
    def _whatsapp_message_snapshot(msg) -> dict:
        """Copy WhatsApp ORM rows into plain data before the DB session closes."""
        created = getattr(msg, "created_date", None)
        return {
            "id": getattr(msg, "id", None),
            "jid": getattr(msg, "jid", "") or "",
            "jid_phone": getattr(msg, "jid_phone", "") or "",
            "sender_push_name": getattr(msg, "sender_push_name", "") or "",
            "sender_phone": getattr(msg, "sender_phone", "") or "",
            "sender_jid": getattr(msg, "sender_jid", "") or "",
            "from_me": bool(getattr(msg, "from_me", False)),
            "chat_type": getattr(msg, "chat_type", "") or "",
            "text": getattr(msg, "text", "") or "",
            "caption": getattr(msg, "caption", "") or "",
            "media_type": getattr(msg, "media_type", "") or "",
            "processed": bool(getattr(msg, "processed", False)),
            "snapshot_group": getattr(msg, "snapshot_group", "") or "",
            "created_date": created,
            "created_date_iso": created.isoformat(timespec="seconds") if created else "unknown-date",
        }

    @staticmethod
    def _whatsapp_snapshot_body(msg: dict) -> str:
        return (msg.get("text") or msg.get("caption") or f"[{msg.get('media_type') or 'message'}]").strip()

    @staticmethod
    def _whatsapp_work_score(text: str) -> int:
        lowered = (text or "").lower()
        return sum(1 for word in WHATSAPP_WORK_KEYWORDS if word in lowered)

    def _action_whatsapp_work_overview(self, limit: int = 50, unprocessed_only: bool = True) -> str:
        from distr.core.db import WhatsAppMessage
        from distr.core.db.kanban import KanbanTicket

        limit = max(1, min(int(limit or 50), 200))
        cutoff = datetime.utcnow() - timedelta(days=14)
        with self._get_session() as s:
            query = (
                s.query(WhatsAppMessage)
                .filter(WhatsAppMessage.from_me.is_(False))
                .filter(WhatsAppMessage.created_date >= cutoff)
            )
            if unprocessed_only:
                query = query.filter((WhatsAppMessage.processed.is_(False)) | (WhatsAppMessage.processed.is_(None)))
            rows = query.order_by(WhatsAppMessage.created_date.desc()).limit(max(limit * 4, 80)).all()
            message_ids = [r.id for r in rows]
            ticketed = set()
            if message_ids:
                ticketed = {
                    tid
                    for (tid,) in s.query(KanbanTicket.whatsapp_message_id)
                    .filter(KanbanTicket.whatsapp_message_id.in_(message_ids))
                    .all()
                    if tid
                }

            candidates = []
            for row in rows:
                body = self._whatsapp_text_for_scoring(row)
                score = self._whatsapp_work_score(body)
                if score <= 0 and not row.media_type:
                    continue
                candidates.append((score, self._whatsapp_message_snapshot(row), body, row.id in ticketed))

            candidates.sort(key=lambda item: (item[0], item[1].get("created_date") or datetime.min), reverse=True)
            candidates = candidates[:limit]

        if not candidates:
            scope = "unprocessed " if unprocessed_only else ""
            return voice_then_reference(
                f"I do not see any recent {scope}WhatsApp messages that clearly look work-related.",
                "No WhatsApp work candidates found. If this looks stale, run action='whatsapp_sync' first.",
            )

        lines = []
        for score, msg, body, has_ticket in candidates:
            sender = msg.get("sender_push_name") or msg.get("sender_phone") or msg.get("sender_jid") or "Unknown"
            phone = msg.get("jid_phone") or (msg.get("jid") or "").split("@")[0] or "unknown"
            state = "ticketed" if has_ticket or msg.get("snapshot_group") else ("processed" if msg.get("processed") else "unprocessed")
            media = f", media={msg.get('media_type')}" if msg.get("media_type") else ""
            created = msg.get("created_date_iso") or "unknown-date"
            lines.append(
                f"- #{msg.get('id')} chat={phone}, sender={sender}, state={state}, score={score}{media}, "
                f"date={created}: {body[:220]}"
            )
        ref = (
            f"Likely work-related WhatsApp messages ({len(candidates)}):\n"
            + "\n".join(lines)
            + "\n\nUse whatsapp_snapshot_to_ticket with message_ids or jid_phone to create tickets. "
            "Use whatsapp_send_message with jid_phone to reply after confirming the response text."
        )
        return voice_then_reference(
            f"I found {len(candidates)} WhatsApp message{'s' if len(candidates) != 1 else ''} that look work-related.",
            ref,
        )

    def _action_whatsapp_latest_activity(self, limit: int = 10) -> str:
        from distr.core.db import WhatsAppMessage, WhatsAppPhoneLink
        from distr.core.db.kanban import KanbanBoard

        limit = max(1, min(int(limit or 10), 50))
        with self._get_session() as s:
            rows = (
                s.query(WhatsAppMessage)
                .order_by(WhatsAppMessage.created_date.desc(), WhatsAppMessage.id.desc())
                .limit(max(limit * 4, 40))
                .all()
            )
            if not rows:
                return voice_then_reference(
                    "I do not have any stored WhatsApp messages yet.",
                    "No WhatsApp messages are stored locally. If WhatsApp is connected, run action='whatsapp_sync' first.",
                )

            links = s.query(WhatsAppPhoneLink).all()
            link_by_phone = {
                (link.phone_number or "").strip(): {
                    "board_id": link.board_id,
                    "auto_snapshot": bool(link.auto_snapshot),
                }
                for link in links
                if (link.phone_number or "").strip()
            }
            board_names: dict[int, str] = {}
            for link in links:
                if link.board_id and link.board_id not in board_names:
                    board = s.query(KanbanBoard).filter(KanbanBoard.id == link.board_id).first()
                    if board:
                        board_names[link.board_id] = board.name or f"Board {board.id}"

            recent_by_chat = []
            seen = set()
            latest_inbound = None
            for msg in rows:
                phone = msg.jid_phone or (msg.jid or "").split("@")[0] or "unknown"
                if latest_inbound is None and not msg.from_me:
                    latest_inbound = self._whatsapp_message_snapshot(msg)
                if phone in seen:
                    continue
                seen.add(phone)
                recent_by_chat.append(self._whatsapp_message_snapshot(msg))
                if len(recent_by_chat) >= limit:
                    break

        if latest_inbound:
            sender = latest_inbound.get("sender_push_name") or latest_inbound.get("sender_phone") or "someone"
            latest_spoken = f"The last WhatsApp message I have is from {sender}."
        else:
            latest_spoken = "The latest stored WhatsApp activity is from you."

        lines = []
        for msg in recent_by_chat:
            phone = msg.get("jid_phone") or (msg.get("jid") or "").split("@")[0] or "unknown"
            sender = "Me" if msg.get("from_me") else (msg.get("sender_push_name") or msg.get("sender_phone") or "Unknown")
            created = msg.get("created_date_iso") or "unknown-date"
            link = link_by_phone.get(phone)
            linked = ""
            if link:
                board_id = link.get("board_id")
                board_name = board_names.get(board_id, f"Board {board_id}")
                linked = f", linked_board={board_name}"
                if link.get("auto_snapshot"):
                    linked += ", auto_snapshot=on"
            lines.append(f"- #{msg.get('id')} chat={phone}, sender={sender}, date={created}{linked}: {self._whatsapp_snapshot_body(msg)[:220]}")

        ref = (
            "Latest WhatsApp activity:\n"
            + "\n".join(lines)
            + "\n\nUse whatsapp_list_messages with jid_phone to read a chat, "
            "or whatsapp_snapshot_to_ticket with message_ids/jid_phone when a thread should become a ticket."
        )
        return voice_then_reference(latest_spoken, ref)

    def _action_whatsapp_list_contacts(self, limit: int = 50) -> str:
        from distr.core.db import WhatsAppMessage, WhatsAppPhoneLink
        from distr.core.db.kanban import KanbanBoard

        limit = max(1, min(int(limit or 50), 200))
        wm = self._get_whatsapp_manager()
        contacts: list[dict] = []
        if wm:
            try:
                raw_contacts = (wm.get_contacts(limit=limit, search="") or {}).get("contacts", [])
                for c in raw_contacts[:limit]:
                    jid = str(c.get("jid") or c.get("id") or "").strip()
                    phone = str(c.get("phone") or (jid.split("@")[0].split(":")[0] if jid else "")).strip()
                    name = str(c.get("name") or c.get("push_name") or c.get("notify") or phone or "Unknown").strip()
                    contacts.append({"name": name, "phone": phone, "jid": jid, "source": "contacts"})
            except Exception as e:
                logger.debug("WhatsApp manager contact list failed, fallback to DB: %s", e)

        with self._get_session() as s:
            rows = (
                s.query(WhatsAppMessage)
                .filter(WhatsAppMessage.from_me.is_(False))
                .order_by(WhatsAppMessage.created_date.desc(), WhatsAppMessage.id.desc())
                .limit(2000)
                .all()
            )
            links = s.query(WhatsAppPhoneLink).all()
            link_by_phone = {
                (link.phone_number or "").strip(): {
                    "board_id": link.board_id,
                    "auto_snapshot": bool(link.auto_snapshot),
                }
                for link in links
                if (link.phone_number or "").strip()
            }
            board_names: dict[int, str] = {}
            for link in links:
                if link.board_id and link.board_id not in board_names:
                    board = s.query(KanbanBoard).filter(KanbanBoard.id == link.board_id).first()
                    if board:
                        board_names[link.board_id] = board.name or f"Board {board.id}"
            row_snapshots = [self._whatsapp_message_snapshot(row) for row in rows]

        seen = {c["phone"] for c in contacts if c.get("phone")}
        inbound_contacts = []
        for msg in row_snapshots:
            phone = msg.get("jid_phone") or msg.get("sender_phone") or (msg.get("jid") or "").split("@")[0]
            if not phone or phone in seen:
                continue
            seen.add(phone)
            inbound_contacts.append({
                "name": msg.get("sender_push_name") or msg.get("sender_phone") or phone,
                "phone": phone,
                "jid": msg.get("jid") or self._jid_from_phone(phone),
                "source": "inbound",
                "last_message_id": msg.get("id"),
                "last_seen": msg.get("created_date_iso") if msg.get("created_date") else "",
                "preview": self._whatsapp_snapshot_body(msg)[:180],
            })
            if len(contacts) + len(inbound_contacts) >= limit:
                break

        combined = (contacts + inbound_contacts)[:limit]
        if not combined:
            return voice_then_reference(
                "I do not have WhatsApp contacts or inbound senders stored yet.",
                "No WhatsApp contacts found. If WhatsApp is connected, run action='whatsapp_sync' or list chats first.",
            )

        lines = []
        for c in combined:
            phone = c.get("phone") or "unknown"
            link = link_by_phone.get(phone)
            linked = ""
            if link:
                board_id = link.get("board_id")
                linked = f", linked_board={board_names.get(board_id, f'Board {board_id}')}"
                if link.get("auto_snapshot"):
                    linked += ", auto_snapshot=on"
            extra = ""
            if c.get("last_message_id"):
                extra = f", last_message=#{c['last_message_id']}"
                if c.get("last_seen"):
                    extra += f", last_seen={c['last_seen']}"
            preview = f": {c.get('preview')}" if c.get("preview") else ""
            lines.append(
                f"- {c.get('name') or phone} ({phone}) [{c.get('source') or 'contact'}]{extra}{linked}{preview}"
            )
        ref = (
            f"WhatsApp contacts and inbound senders ({len(combined)}):\n"
            + "\n".join(lines)
            + "\n\nUse whatsapp_list_messages with jid_phone to read a thread, "
            "whatsapp_snapshot_to_ticket to create a ticket, or whatsapp_send_message to reply."
        )
        return voice_then_reference(
            f"I found {len(combined)} WhatsApp contact{'s' if len(combined) != 1 else ''} or inbound sender{'s' if len(combined) != 1 else ''}.",
            ref,
        )

    def _action_whatsapp_list_chats(self, limit: int = 50) -> str:
        from distr.core.db import WhatsAppMessage

        limit = max(1, min(int(limit or 50), 200))
        wm = self._get_whatsapp_manager()
        if wm:
            try:
                chats = (wm.get_chats(limit=limit, offset=0, search="") or {}).get("chats", [])
                if chats:
                    lines = []
                    for c in chats[:limit]:
                        jid = str(c.get("jid") or "")
                        name = c.get("name") or c.get("subject") or jid.split("@")[0] or "Unknown"
                        lines.append(f"- {name} ({jid})")
                    ref = "WhatsApp chats:\n" + "\n".join(lines)
                    spoken = "I listed WhatsApp chats; names and addresses are below."
                    return voice_then_reference(spoken, ref)
            except Exception as e:
                logger.debug("WhatsApp manager chat list failed, fallback to DB: %s", e)

        with self._get_session() as s:
            rows = (
                s.query(WhatsAppMessage)
                .order_by(WhatsAppMessage.whatsapp_timestamp.desc())
                .limit(2000)
                .all()
            )
            row_snapshots = [self._whatsapp_message_snapshot(row) for row in rows]
        seen = {}
        for m in row_snapshots:
            phone = m.get("jid_phone") or (m.get("jid") or "").split("@")[0]
            if not phone or phone in seen:
                continue
            chat_name = m.get("sender_push_name") or m.get("sender_phone") or phone
            if (m.get("chat_type") or "").lower() == "group":
                chat_name = phone
            seen[phone] = {"name": chat_name, "jid": m.get("jid") or self._jid_from_phone(phone), "chat_type": m.get("chat_type") or "private"}
            if len(seen) >= limit:
                break
        if not seen:
            return voice_then_reference(
                "No WhatsApp chats are stored yet.",
                "No WhatsApp chats found.",
            )
        lines = [f"- {v['name']} ({v['jid']}) [{v['chat_type']}]" for v in seen.values()]
        ref = "WhatsApp chats:\n" + "\n".join(lines)
        spoken = "Here are WhatsApp chats from recent stored messages."
        return voice_then_reference(spoken, ref)

    def _action_whatsapp_list_messages(self, jid_phone: str, limit: int = 50, unprocessed_only: bool = False) -> str:
        from distr.core.db import WhatsAppMessage

        phone = (jid_phone or "").strip()
        if not phone:
            return voice_then_reference(
                "I need a chat phone key or JID to read WhatsApp messages.",
                "Please provide jid_phone for whatsapp_list_messages.",
            )
        limit = max(1, min(int(limit or 50), 200))

        wm = self._get_whatsapp_manager()
        if wm:
            try:
                data = wm.get_stored_messages(
                    jid_phone=phone,
                    limit=limit,
                    offset=0,
                    unprocessed_only=bool(unprocessed_only),
                ) or {}
                msgs = data.get("messages") or []
                if not msgs:
                    return voice_then_reference(
                        "That chat has no stored messages yet.",
                        f"No WhatsApp messages found for '{phone}'.",
                    )
                lines = []
                for m in msgs[-limit:]:
                    who = "Me" if m.get("from_me") else (m.get("sender_push_name") or m.get("sender_phone") or "Unknown")
                    body = (m.get("text") or m.get("caption") or f"[{m.get('media_type') or 'message'}]").strip()
                    lines.append(f"- #{m.get('id')} {who}: {body[:180]}")
                ref = f"WhatsApp messages for '{phone}' ({len(msgs)}):\n" + "\n".join(lines)
                spoken = f"I pulled {len(msgs)} messages from that WhatsApp chat."
                return voice_then_reference(spoken, ref)
            except Exception as e:
                logger.debug("WhatsApp manager message list failed, fallback to DB: %s", e)

        with self._get_session() as s:
            query = s.query(WhatsAppMessage).filter(WhatsAppMessage.jid_phone == phone)
            if unprocessed_only:
                query = query.filter(WhatsAppMessage.processed == False)
            rows = list(
                reversed(
                    query.order_by(
                        WhatsAppMessage.whatsapp_timestamp.desc(),
                        WhatsAppMessage.id.desc(),
                    ).limit(limit).all()
                )
            )
            row_snapshots = [self._whatsapp_message_snapshot(row) for row in rows]
        if not row_snapshots:
            return voice_then_reference(
                "That chat has no stored messages yet.",
                f"No WhatsApp messages found for '{phone}'.",
            )
        lines = []
        for m in row_snapshots:
            who = "Me" if m.get("from_me") else (m.get("sender_push_name") or m.get("sender_phone") or "Unknown")
            lines.append(f"- #{m.get('id')} {who}: {self._whatsapp_snapshot_body(m)[:180]}")
        ref = f"WhatsApp messages for '{phone}' ({len(row_snapshots)}):\n" + "\n".join(lines)
        spoken = f"I pulled {len(row_snapshots)} messages from that WhatsApp chat."
        return voice_then_reference(spoken, ref)

    def _action_whatsapp_mark_processed(
        self,
        jid_phone: str = "",
        message_ids: Optional[List[int]] = None,
        processed: bool = True,
    ) -> str:
        from distr.core.db import WhatsAppMessage

        message_ids = [int(mid) for mid in (message_ids or []) if mid]
        phone = (jid_phone or "").strip()
        if not message_ids and not phone:
            return voice_then_reference(
                "I need message IDs or a WhatsApp chat key to update message state.",
                "Provide message_ids or jid_phone for whatsapp_mark_processed.",
            )

        with self._get_session() as s:
            query = s.query(WhatsAppMessage)
            if message_ids:
                query = query.filter(WhatsAppMessage.id.in_(message_ids))
            else:
                query = query.filter(WhatsAppMessage.jid_phone == phone)
            rows = query.all()
            for msg in rows:
                msg.processed = bool(processed)
                msg.processed_date = datetime.utcnow() if processed else None

        state = "handled" if processed else "unhandled"
        scope = f"{len(rows)} message(s)"
        if phone and not message_ids:
            scope += f" in chat {phone}"
        return voice_then_reference(
            f"I marked {scope} as {state}.",
            f"Updated WhatsApp processed={processed} for {scope}.",
        )

    @staticmethod
    def _name_key(value: str) -> str:
        normalized = unicodedata.normalize("NFKD", value or "")
        ascii_value = normalized.encode("ascii", "ignore").decode("ascii")
        return re.sub(r"[^a-z0-9]", "", ascii_value.lower())

    def _name_matches(self, candidate: str, hint: str, *, fuzzy: bool = True) -> bool:
        candidate_key = self._name_key(candidate)
        hint_key = self._name_key(hint)
        if not candidate_key or not hint_key:
            return False
        if candidate_key == hint_key or candidate_key in hint_key or hint_key in candidate_key:
            return True
        return fuzzy and min(len(candidate_key), len(hint_key)) >= 5 and SequenceMatcher(
            None,
            candidate_key,
            hint_key,
        ).ratio() >= 0.70

    def _extract_project_or_board_hint(self, text: str) -> str:
        cleaned = (text or "").strip()
        if not cleaned:
            return ""
        lowered = cleaned.lower()
        sender_hint = self._extract_whatsapp_sender_hint(cleaned)
        if sender_hint:
            lowered = re.sub(
                r"\bfrom\s+" + re.escape(sender_hint.lower()) + r"\b",
                " ",
                lowered,
                flags=re.IGNORECASE,
            )
        for phrase in (
            "whatsapp feed",
            "whats app feed",
            "whatsapp messages",
            "whats app messages",
            "whatsapp",
            "project",
            "workflow area",
            "workflows area",
            "snapshot",
            "fetch",
            "look at",
            "go look at",
            "from the",
            "from",
            "the",
            "new messages",
            "messages",
            "feed",
            "group",
            "chat",
            "create a ticket",
            "create ticket",
            "out of them",
            "recent",
            "latest",
            "last couple",
            "last few",
        ):
            lowered = re.sub(r"\b" + re.escape(phrase) + r"\b", " ", lowered)
        return re.sub(r"\s+", " ", lowered).strip(" .,:;-")

    def _extract_whatsapp_sender_hint(self, text: str) -> str:
        lowered = (text or "").strip()
        if not lowered:
            return ""
        match = re.search(r"\bfrom\s+([A-Za-z][A-Za-z .'-]{1,40})(?:\b|$)", lowered, flags=re.IGNORECASE)
        if not match:
            return ""
        hint = match.group(1)
        hint = re.split(
            r"\b(?:and|with|has|have|having|in|on|at|for|group|chat|messages?|message|whatsapp|ticket|snapshot|recent|latest|last|couple|few)\b",
            hint,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0]
        return hint.strip(" .,:;-")

    def _select_whatsapp_messages_for_request(self, messages: list[dict], text: str) -> list[dict]:
        if not messages:
            return []
        request = (text or "").lower()
        sender_hint = self._extract_whatsapp_sender_hint(text)
        wants_recent_slice = bool(re.search(r"\b(last couple|last few|recent|latest)\b", request))
        if sender_hint:
            matches = []
            for index, msg in enumerate(messages):
                sender = msg.get("sender_push_name") or msg.get("sender_phone") or msg.get("sender_jid") or ""
                if self._name_matches(sender, sender_hint, fuzzy=True):
                    matches.append(index)
            if matches:
                latest = matches[-1]
                if any(
                    phrase in request
                    for phrase in ("ticket", "snapshot", "screenshot", "screen shot", "photo", "message")
                ) or wants_recent_slice:
                    start = max(0, latest - 1)
                    end = min(len(messages), latest + 4)
                    return messages[start:end]
                return [messages[i] for i in matches]
        if wants_recent_slice:
            return messages[-6:]
        return messages

    def _resolve_whatsapp_feed_scope(
        self,
        *,
        project_id: Optional[int] = None,
        project_name: str = "",
        board_id: Optional[int] = None,
        board_name: str = "",
        text: str = "",
    ) -> dict:
        from distr.core.db.projects import Project
        from distr.core.db.kanban import KanbanBoard
        from distr.core.db import WhatsAppPhoneLink

        hint = (project_name or board_name or self._extract_project_or_board_hint(text)).strip()
        hint_key = self._name_key(hint)

        with self._get_session() as s:
            project = None
            if project_id:
                project = orm_get_by_id(s, Project, int(project_id))
            if not project and hint:
                projects = s.query(Project).filter(Project.deleted_at.is_(None)).order_by(Project.name.asc()).all()
                for candidate in projects:
                    if candidate.name and candidate.name.lower() == hint.lower():
                        project = candidate
                        break
                if not project:
                    for candidate in projects:
                        if self._name_matches(candidate.name or "", hint):
                            project = candidate
                            break
                if not project:
                    text_key = self._name_key(text)
                    for candidate in projects:
                        key = self._name_key(candidate.name or "")
                        if key and key in text_key:
                            project = candidate
                            break

            board_query = s.query(KanbanBoard).filter((KanbanBoard.archived == False) | (KanbanBoard.archived == None))
            boards = []
            if board_id:
                b = orm_get_by_id(s, KanbanBoard, int(board_id))
                if b:
                    boards = [b]
            if not boards and board_name:
                boards = [
                    b for b in board_query.all()
                    if self._name_matches(b.name or "", board_name)
                ]
            if not boards and project:
                candidates = []
                if getattr(project, "kanban_board_id", None):
                    b = orm_get_by_id(s, KanbanBoard, int(project.kanban_board_id))
                    if b:
                        candidates.append(b)
                candidates.extend(
                    s.query(KanbanBoard)
                    .filter(KanbanBoard.default_project_id == project.id)
                    .filter((KanbanBoard.archived == False) | (KanbanBoard.archived == None))
                    .order_by(KanbanBoard.position.asc(), KanbanBoard.id.asc())
                    .all()
                )
                project_key = self._name_key(project.name or "")
                candidates.extend([
                    b for b in board_query.all()
                    if project_key and self._name_matches(b.name or "", project.name or "")
                ])
                seen_ids = set()
                boards = []
                for b in candidates:
                    if b.id in seen_ids:
                        continue
                    seen_ids.add(b.id)
                    boards.append(b)
            if not boards and hint:
                boards = [
                    b for b in board_query.all()
                    if hint_key and self._name_matches(b.name or "", hint)
                ]
            if not boards and hint:
                linked_board_ids = {
                    link.board_id
                    for link in s.query(WhatsAppPhoneLink).all()
                    if link.board_id and self._name_matches(link.contact_name or link.phone_number or link.phone_jid or "", hint)
                }
                if linked_board_ids:
                    boards = [
                        b for b in board_query.all()
                        if b.id in linked_board_ids
                    ]

            scoped = []
            for board in boards:
                links = (
                    s.query(WhatsAppPhoneLink)
                    .filter(WhatsAppPhoneLink.board_id == board.id)
                    .order_by(WhatsAppPhoneLink.auto_snapshot.desc(), WhatsAppPhoneLink.id.asc())
                    .all()
                )
                if not links:
                    continue
                scoped.append({
                    "board": self._board_dict(board),
                    "links": [
                        {
                            "id": link.id,
                            "phone_jid": link.phone_jid or "",
                            "phone_number": link.phone_number or "",
                            "contact_name": link.contact_name or "",
                            "auto_snapshot": bool(link.auto_snapshot),
                        }
                        for link in links
                    ],
                })

            project_row = None
            if project:
                project_row = {"id": project.id, "name": project.name or f"Project {project.id}"}

        return {"project": project_row, "boards": scoped, "hint": hint}

    @staticmethod
    def _whatsapp_link_identifiers(link: dict) -> list[str]:
        identifiers = []
        for value in (link.get("phone_jid"), link.get("phone_number")):
            value = (value or "").strip()
            if not value:
                continue
            identifiers.append(value)
            if "@" in value:
                identifiers.append(value.split("@", 1)[0])
            elif value.isdigit():
                identifiers.append(f"{value}@s.whatsapp.net")
                identifiers.append(f"{value}@g.us")
        return list(dict.fromkeys(identifiers))

    def _collect_whatsapp_feed_messages(self, scope: dict, *, limit: int = 50, message_ids: Optional[List[int]] = None) -> list[dict]:
        from sqlalchemy import or_
        from distr.core.db import WhatsAppMessage
        from distr.core.db.kanban import KanbanTicket

        limit = max(1, min(int(limit or 50), 500))
        clean_ids = [int(mid) for mid in (message_ids or []) if mid]
        collected = []
        with self._get_session() as s:
            existing_ticket_message_ids = {
                row[0]
                for row in s.query(KanbanTicket.whatsapp_message_id)
                .filter(KanbanTicket.whatsapp_message_id.isnot(None))
                .all()
                if row[0]
            }
            for board_scope in scope.get("boards") or []:
                board = board_scope.get("board") or {}
                for link in board_scope.get("links") or []:
                    identifiers = self._whatsapp_link_identifiers(link)
                    if not identifiers:
                        continue
                    query = s.query(WhatsAppMessage).filter(
                        or_(
                            WhatsAppMessage.jid.in_(identifiers),
                            WhatsAppMessage.jid_phone.in_(identifiers),
                            WhatsAppMessage.sender_jid.in_(identifiers),
                            WhatsAppMessage.sender_phone.in_(identifiers),
                        )
                    )
                    if clean_ids:
                        query = query.filter(WhatsAppMessage.id.in_(clean_ids))
                    else:
                        query = query.filter(WhatsAppMessage.snapshot_group.is_(None))
                        if existing_ticket_message_ids:
                            query = query.filter(~WhatsAppMessage.id.in_(existing_ticket_message_ids))
                    rows = (
                        query.order_by(WhatsAppMessage.whatsapp_timestamp.desc(), WhatsAppMessage.id.desc())
                        .limit(limit)
                        .all()
                    )
                    for row in reversed(rows):
                        msg = self._whatsapp_message_snapshot(row)
                        msg["board_id"] = board.get("id")
                        msg["board_name"] = board.get("name") or ""
                        msg["link_id"] = link.get("id")
                        msg["link_name"] = link.get("contact_name") or link.get("phone_number") or link.get("phone_jid") or ""
                        collected.append(msg)
        seen = set()
        unique = []
        for msg in collected:
            mid = msg.get("id")
            if mid in seen:
                continue
            seen.add(mid)
            unique.append(msg)
        unique.sort(key=lambda m: (m.get("created_date") or datetime.min, m.get("id") or 0))
        return unique[-limit:]

    def _format_whatsapp_feed_preview(self, messages: list[dict]) -> str:
        lines = []
        for msg in messages:
            who = "Me" if msg.get("from_me") else (msg.get("sender_push_name") or msg.get("sender_phone") or "Unknown")
            media = f" [{msg.get('media_type')}]" if msg.get("media_type") else ""
            lines.append(
                f"- #{msg.get('id')} {msg.get('created_date_iso')} {who}{media}: "
                f"{self._whatsapp_snapshot_body(msg)[:240]}"
            )
        return "\n".join(lines)

    def _action_whatsapp_project_feed(
        self,
        *,
        project_id: Optional[int] = None,
        project_name: str = "",
        board_id: Optional[int] = None,
        board_name: str = "",
        text: str = "",
        limit: int = 50,
    ) -> str:
        scope = self._resolve_whatsapp_feed_scope(
            project_id=project_id,
            project_name=project_name,
            board_id=board_id,
            board_name=board_name,
            text=text,
        )
        if not scope.get("boards"):
            target = scope.get("hint") or project_name or board_name or "that project"
            return voice_then_reference(
                f"I could not find a WhatsApp-linked board for {target}.",
                "No board with a WhatsApp link resolved from the project/board name. Link the board to a WhatsApp chat first.",
            )
        messages = self._collect_whatsapp_feed_messages(scope, limit=limit)
        messages = self._select_whatsapp_messages_for_request(messages, text)
        board_names = ", ".join(dict.fromkeys(b["board"]["name"] for b in scope["boards"]))
        if not messages:
            return voice_then_reference(
                f"I do not see unticketed WhatsApp messages for {board_names}.",
                f"Resolved WhatsApp-linked boards: {board_names}. No unticketed messages found.",
            )
        ids = [m["id"] for m in messages if m.get("id")]
        project_label = (scope.get("project") or {}).get("name") or board_names
        spoken = (
            f"I found {len(messages)} unticketed WhatsApp message{'s' if len(messages) != 1 else ''} "
            f"for {project_label}. Would you like me to create one backlog ticket from this snapshot?"
        )
        ref = (
            f"WhatsApp feed preview for {project_label} ({board_names})\n"
            f"message_ids={ids}\n\n"
            f"{self._format_whatsapp_feed_preview(messages)}\n\n"
            "If confirmed, call create_ticket with action='whatsapp_project_snapshot_to_ticket' "
            f"and message_ids={ids}."
        )
        sender_hint = self._extract_whatsapp_sender_hint(text)
        if sender_hint:
            ref = f"Anchored on sender: {sender_hint}\n" + ref
        return voice_then_reference(spoken, ref)

    def _action_whatsapp_project_snapshot_to_ticket(
        self,
        *,
        project_id: Optional[int] = None,
        project_name: str = "",
        board_id: Optional[int] = None,
        board_name: str = "",
        text: str = "",
        title: str = "",
        message_ids: Optional[List[int]] = None,
        limit: int = 50,
    ) -> str:
        scope = self._resolve_whatsapp_feed_scope(
            project_id=project_id,
            project_name=project_name,
            board_id=board_id,
            board_name=board_name,
            text=text,
        )
        if not scope.get("boards"):
            target = scope.get("hint") or project_name or board_name or "that project"
            return voice_then_reference(
                f"I could not find a WhatsApp-linked board for {target}.",
                "No board with a WhatsApp link resolved from the project/board name.",
            )
        messages = self._collect_whatsapp_feed_messages(scope, limit=limit, message_ids=message_ids)
        if not message_ids:
            messages = self._select_whatsapp_messages_for_request(messages, text)
        if not messages:
            board_names = ", ".join(dict.fromkeys(b["board"]["name"] for b in scope["boards"]))
            return voice_then_reference(
                f"I do not see unticketed WhatsApp messages for {board_names}.",
                "No WhatsApp messages available to snapshot.",
            )
        board_id_for_ticket = messages[-1].get("board_id") or scope["boards"][0]["board"]["id"]
        ids = [m["id"] for m in messages if m.get("id")]
        project_label = (scope.get("project") or {}).get("name") or messages[-1].get("board_name") or "WhatsApp"
        ticket_title = title or f"WhatsApp snapshot for {project_label}"
        return self._action_whatsapp_snapshot_to_ticket(
            board_id=board_id_for_ticket,
            message_ids=ids,
            title=ticket_title,
        )

    def _resolve_whatsapp_draft_target(
        self,
        jid: str = "",
        jid_phone: str = "",
        board_id: Optional[int] = None,
        board_name: str = "",
    ) -> tuple:
        """Return (phone, jid, board_id, contact_name) for draft actions."""
        from distr.core.kanban.whatsapp_compose_drafts import resolve_board_linked_jid

        phone = (jid_phone or "").strip()
        resolved_jid = (jid or "").strip()
        resolved_board_id = board_id or None
        contact_name = ""

        if not phone and (board_id or (board_name or "").strip()):
            linked_phone, linked_jid, linked_board_id, linked_name = resolve_board_linked_jid(
                board_id=board_id or None,
                board_name=board_name,
            )
            if not linked_phone:
                return None, None, linked_board_id, None
            phone = linked_phone
            resolved_jid = resolved_jid or linked_jid or ""
            resolved_board_id = linked_board_id
            contact_name = linked_name or ""

        if not phone and resolved_jid:
            phone = resolved_jid.split("@")[0]

        if phone and not resolved_jid:
            resolved_jid = self._jid_from_phone(phone)

        return phone or None, resolved_jid or None, resolved_board_id, contact_name or None

    def _action_whatsapp_set_draft(
        self,
        jid: str = "",
        jid_phone: str = "",
        text: str = "",
        board_id: Optional[int] = None,
        board_name: str = "",
    ) -> str:
        from distr.core.kanban.whatsapp_compose_drafts import WHATSAPP_DRAFT_STYLE_HINT, save_compose_draft

        phone, resolved_jid, resolved_board_id, contact_name = self._resolve_whatsapp_draft_target(
            jid=jid,
            jid_phone=jid_phone,
            board_id=board_id,
            board_name=board_name,
        )
        if not phone:
            if board_id or (board_name or "").strip():
                return voice_then_reference(
                    "That board is not linked to a WhatsApp chat.",
                    f"No WhatsApp link found for board {board_name or board_id}.",
                )
            return voice_then_reference(
                "I need a WhatsApp chat or a board linked to WhatsApp.",
                "Provide jid_phone, jid, or board_name/board_id with a WhatsApp link for whatsapp_set_draft.",
            )

        body = (text or "").strip()
        if not body:
            return voice_then_reference(
                "Say what draft message to leave in WhatsApp.",
                "Provide text for whatsapp_set_draft.",
            )

        draft = save_compose_draft(
            jid_phone=phone,
            text=body,
            jid=resolved_jid,
            contact_name=contact_name,
            source="agent",
            board_id=resolved_board_id,
            sanitize=True,
        )
        preview = (draft or {}).get("text", "")[:200]
        label = contact_name or phone
        return voice_then_reference(
            f"Draft saved for {label}. Review it in WhatsApp before sending.",
            (
                f"WhatsApp draft for {phone} ({label}):\n{preview}\n\n"
                f"Style note: {WHATSAPP_DRAFT_STYLE_HINT}\n"
                "Draft is in the WhatsApp composer only; user must send from the UI."
            ),
        )

    def _action_whatsapp_get_draft(
        self,
        jid_phone: str = "",
        board_id: Optional[int] = None,
        board_name: str = "",
    ) -> str:
        from distr.core.kanban.whatsapp_compose_drafts import get_compose_draft

        phone, _, _, contact_name = self._resolve_whatsapp_draft_target(
            jid_phone=jid_phone,
            board_id=board_id,
            board_name=board_name,
        )
        if not phone:
            if board_id or (board_name or "").strip():
                return voice_then_reference(
                    "That board is not linked to a WhatsApp chat.",
                    f"No WhatsApp link found for board {board_name or board_id}.",
                )
            return voice_then_reference(
                "I need a WhatsApp chat or board link to read a draft.",
                "Provide jid_phone or board_name/board_id for whatsapp_get_draft.",
            )

        draft = get_compose_draft(phone)
        label = contact_name or phone
        if not draft:
            return voice_then_reference(
                f"No draft waiting for {label}.",
                f"No WhatsApp compose draft stored for {phone}.",
            )

        source = draft.get("source") or "user"
        pending = " (awaiting user review)" if source == "agent" else ""
        return voice_then_reference(
            f"There is a draft for {label}{pending}.",
            (
                f"WhatsApp draft for {phone} ({label}){pending}:\n"
                f"{draft.get('text', '')}\n"
                f"source={source}"
            ),
        )

    def _action_whatsapp_list_drafts(self) -> str:
        from distr.core.kanban.whatsapp_compose_drafts import list_compose_drafts

        drafts = list_compose_drafts()
        if not drafts:
            return voice_then_reference(
                "No WhatsApp drafts are waiting.",
                "No WhatsApp compose drafts stored.",
            )

        lines = []
        for d in drafts[:25]:
            label = d.get("contact_name") or d.get("jid_phone") or "chat"
            preview = (d.get("text") or "")[:80].replace("\n", " ")
            source = d.get("source") or "user"
            flag = " [agent, needs review]" if source == "agent" else ""
            lines.append(f"- {label} ({d.get('jid_phone')}): {preview}{flag}")

        ref = "WhatsApp drafts awaiting send:\n" + "\n".join(lines)
        agent_count = sum(1 for d in drafts if (d.get("source") or "") == "agent")
        voice = f"{len(drafts)} WhatsApp draft{'s' if len(drafts) != 1 else ''} waiting."
        if agent_count:
            voice += f" {agent_count} need your review."
        return voice_then_reference(voice, ref)

    def _action_whatsapp_send_message(self, jid: str, jid_phone: str, text: str) -> str:
        message_text = (text or "").strip()
        target_jid = (jid or "").strip() or self._jid_from_phone(jid_phone)
        if not target_jid:
            return voice_then_reference(
                "I need a chat address or phone number to send WhatsApp.",
                "Please provide jid or jid_phone for whatsapp_send_message.",
            )
        if not message_text:
            return voice_then_reference(
                "Say what message to send on WhatsApp.",
                "Please provide text for whatsapp_send_message.",
            )

        # Nothing reaches a client without the user's approval. This tool action used to
        # post straight to the relay (bypassing dry-run too); it now leaves a draft, and
        # the approved send lives in whatsapp_toolkit (draft token + explicit approval).
        drafted = self._action_whatsapp_set_draft(jid=jid, jid_phone=jid_phone, text=message_text)
        return f"Not sent. {drafted}"

    def _action_whatsapp_snapshot_to_ticket(
        self,
        board_id: Optional[int] = None,
        board_name: str = "",
        jid_phone: str = "",
        message_ids: Optional[List[int]] = None,
        title: str = "",
    ) -> str:
        from distr.core.db import WhatsAppMessage
        from distr.core.db.kanban import KanbanLane, KanbanTicket, KanbanTicketFile

        message_ids = message_ids or []
        board = self._find_board(board_id, board_name)
        if not board:
            return voice_then_reference(
                "I need a board name or ID for that WhatsApp snapshot.",
                "Board not found for whatsapp_snapshot_to_ticket. Provide board_id or board_name.",
            )
        lane = self._find_lane(board["id"], "")
        if not lane:
            return voice_then_reference(
                "That board has no lanes yet.",
                f"No lanes found in board '{board['name']}'.",
            )

        with self._get_session() as s:
            query = s.query(WhatsAppMessage)
            if message_ids:
                query = query.filter(WhatsAppMessage.id.in_(message_ids))
            else:
                if not jid_phone:
                    return voice_then_reference(
                        "Pass message IDs or a chat phone key for the snapshot.",
                        "Provide message_ids or jid_phone for whatsapp_snapshot_to_ticket.",
                    )
                query = query.filter(WhatsAppMessage.jid_phone == jid_phone)
            msgs = query.order_by(WhatsAppMessage.whatsapp_timestamp.asc()).all()
            if not msgs:
                return voice_then_reference(
                    "There were no messages to snapshot.",
                    "No WhatsApp messages found for snapshot.",
                )

            # Telegram, desktop, and web intake must produce the same portable
            # evidence. Enrich voice/video captions before composing the ticket
            # so transcripts are not lost simply because intake began remotely.
            try:
                from distr.gui.web.routes.kanban import _ensure_whatsapp_messages_enriched

                _ensure_whatsapp_messages_enriched(msgs)
                s.flush()
            except Exception:
                logger.warning("WhatsApp media enrichment failed during agent snapshot", exc_info=True)

            lane_obj = orm_get_by_id(s, KanbanLane, lane["id"])
            if not lane_obj:
                return voice_then_reference(
                    "The board lane for that snapshot is missing.",
                    "Lane not found for snapshot ticket.",
                )

            base_phone = msgs[0].jid_phone or jid_phone or "unknown"
            ticket_title = (title or "").strip() or f"[WA Snapshot] {base_phone} ({len(msgs)} messages)"
            lines = [f"WhatsApp snapshot from {base_phone}", ""]
            for m in msgs:
                who = "Me" if m.from_me else (m.sender_push_name or m.sender_phone or "Unknown")
                body = (m.text or m.caption or f"[{m.media_type or 'message'}]").strip()
                lines.append(f"- #{m.id} {who}: {body[:400]}")
            description = "\n".join(lines)

            max_pos = max([t.position for t in lane_obj.tickets], default=-1)
            ticket = KanbanTicket(
                lane_id=lane_obj.id,
                title=ticket_title[:250],
                description=description,
                priority="medium",
                complexity=infer_ticket_complexity(ticket_title, description, file_count=len([m for m in msgs if m.media_type])),
                position=max_pos + 1,
                whatsapp_message_id=msgs[-1].id,
                whatsapp_message_wa_id=msgs[-1].message_id,
                source_chat_id=self._source_chat_id_for_new_ticket(),
                source_provider="whatsapp",
                source_external_id=msgs[-1].message_id,
                source_thread_id=msgs[-1].jid or base_phone,
                source_contact=msgs[-1].sender_push_name or msgs[-1].sender_phone or base_phone,
                source_label="WhatsApp",
                linked_project_id=board.get("default_project_id"),
                linked_workflow_id=board.get("default_workflow_id"),
                send_to_cli=bool(board.get("send_to_cli")),
            )
            s.add(ticket)
            s.flush()

            snapshot_group = f"{ticket.id}_{lane_obj.id}"
            for m in msgs:
                m.processed = True
                m.snapshot_group = snapshot_group
                wa_disk = resolve_whatsapp_media_disk_path(m.media_local_path or "")
                if wa_disk and os.path.exists(wa_disk):
                    safe_name = os.path.basename(wa_disk)
                    s.add(KanbanTicketFile(
                        ticket_id=ticket.id,
                        filename=safe_name,
                        file_path=wa_disk,
                        description=f"WhatsApp {m.media_type or 'media'}: {safe_name}",
                    ))

            created_id = ticket.id
            created_title = ticket.title
            source_jid = msgs[-1].jid or ""
            source_contact = msgs[-1].sender_push_name or msgs[-1].sender_phone or base_phone
            lifecycle_message_ids = [int(m.id) for m in msgs]

        try:
            from distr.core.kanban.whatsapp_work_lifecycle import record_ticket_created

            record_ticket_created(
                ticket_id=created_id,
                board_id=board["id"],
                project_id=board.get("default_project_id"),
                source_jid=source_jid,
                source_phone=base_phone,
                source_contact=source_contact,
                message_ids=lifecycle_message_ids,
            )
        except Exception:
            logger.warning("Could not persist WhatsApp work lifecycle", exc_info=True)

        ref = (
            f"Created ticket #{created_id} on board '{board['name']}' from {len(msgs)} WhatsApp messages: {created_title}\n"
            f"WhatsApp source chat: {base_phone}\n"
            f"Reply path: use action='whatsapp_send_message' with jid_phone='{base_phone}' after confirming reply text."
        )
        spoken = f"I turned those WhatsApp messages into a ticket on {board['name']}."
        return voice_then_reference(spoken, ref)

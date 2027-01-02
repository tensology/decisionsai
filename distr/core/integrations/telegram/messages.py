"""Inbound message handling mixin — dedup, voice, file, group tracking, batching."""

import hashlib
import json
import logging
import queue
import re
import tempfile
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, Any

try:
    import requests
except ImportError:
    requests = None

from PySide6.QtCore import Slot

from distr.core.integrations.telegram.utils import (
    hash_channel_id,
    relay_internal_token,
    set_remote_channel_nonce,
)

logger = logging.getLogger(__name__)

_TELEGRAM_FILE_CONTEXT_SECONDS = 120
_TELEGRAM_FILE_WAIT_SECONDS = 10


@dataclass(frozen=True)
class _DownloadedTelegramFile:
    chat_id: str
    source_message_id: str
    path: str
    kind: str
    name: str
    mime_type: str
    caption: str
    received_at: float


def _is_remote_reload_request(text: str) -> bool:
    normalized = re.sub(r"\s+", " ", (text or "").lower().strip())
    return bool(re.fullmatch(
        r"(?:please )?(?:"
        r"remote reload|reload remote|"
        r"remote refresh|refresh remote|"
        r"remote reset|reset remote|"
        r"remote rotate|rotate remote|"
        r"remote control reload|reload remote control|"
        r"refresh remote link|new remote link|rotate remote link"
        r")(?: please)?",
        normalized,
    ))


def _is_remote_control_request(text: str) -> bool:
    normalized = re.sub(r"\s+", " ", (text or "").lower().strip())
    return bool(re.fullmatch(
        r"(?:please )?(?:"
        r"remote|remote control|remote link|"
        r"open remote|open remote control|"
        r"show remote|show remote control|"
        r"get remote|send remote|send remote link|"
        r"control link"
        r")(?: please)?",
        normalized,
    ))


def _canonical_batch_source_message_id(message_ids) -> Optional[str]:
    """Return a stable Telegram source id for one message or a burst."""
    unique_ids = []
    for message_id in message_ids:
        value = str(message_id or "").strip()
        if value and value not in unique_ids:
            unique_ids.append(value)
    if not unique_ids:
        return None
    if len(unique_ids) == 1:
        return unique_ids[0]
    digest = hashlib.sha256("\n".join(unique_ids).encode("utf-8")).hexdigest()
    return f"batch:{digest}"


class TelegramMessagesMixin:
    """Handles incoming Telegram messages, voice notes, files, and group tracking."""

    def _rotate_remote_channel(
        self,
        chat_id,
        telegram_user_id=None,
    ) -> tuple[Optional[str], Optional[str]]:
        """Ask the relay to rotate the remote channel and expire the prior link immediately."""
        import requests

        server_url = str(getattr(self, "server_url", "") or "wss://decisions.tensology.com/ws/telegram")
        base = server_url.split("/ws/")[0]
        base = base.replace("wss://", "https://").replace("ws://", "http://").rstrip("/")
        api_url = f"{base}/api/remote/channel/rotate"

        relay_token = relay_internal_token()
        headers = {"Content-Type": "application/json"}
        if relay_token:
            headers["X-Relay-Internal-Token"] = relay_token

        payload: Dict[str, Any] = {"chat_id": chat_id}
        if telegram_user_id is not None:
            payload["telegram_user_id"] = telegram_user_id

        try:
            response = requests.post(api_url, json=payload, headers=headers, timeout=15)
        except Exception as exc:
            return None, str(exc)

        if response.status_code != 200:
            detail = ""
            try:
                body = response.json()
                detail = str(body.get("detail") or body.get("error") or "").strip()
            except Exception:
                detail = (response.text or "").strip()[:200]
            return None, f"HTTP {response.status_code}" + (f": {detail}" if detail else "")

        try:
            data = response.json()
        except Exception as exc:
            return None, f"Invalid relay response: {exc}"

        new_nonce = str(data.get("nonce") or "").strip()
        new_channel = str(data.get("channel") or "").strip()
        if not new_nonce or not new_channel:
            return None, "Relay did not return a rotated channel"

        set_remote_channel_nonce(chat_id, new_nonce)
        if telegram_user_id is not None:
            set_remote_channel_nonce(telegram_user_id, new_nonce)

        webrtc_server = getattr(self, "_webrtc_server", None)
        if webrtc_server is not None:
            try:
                webrtc_server.close(None)
            except Exception as exc:
                logger.debug("WebRTC close during remote channel rotation failed cleanly: %s", exc)

        remote_url = str(data.get("remote_url") or "").strip() or f"{base}/api/remote/?channel={new_channel}"
        return remote_url, None

    def _handle_telegram_message(self, wrapper_data: Dict[str, Any]):
        """Logic extracted from old implementation to process inbound messages."""
        inner_data = wrapper_data.get("data", {})
        # Old relay versions may still forward an already-handled Tensology
        # button. Never send its bearer-like approval token into an LLM prompt.
        if str(inner_data.get("callback_data") or "").startswith("tns:"):
            return
        paired_owner = getattr(self, "telegram_user_id", None)
        is_callback = bool(inner_data.get('callback_data'))
        if is_callback:
            from distr.core.incoming.telegram_updates import _recipient_id

            owner = _recipient_id(paired_owner)
            sender = (inner_data.get("from") or {}).get("id")
            if (owner is None or _recipient_id(inner_data.get("chat_id")) != owner
                    or (sender is not None and _recipient_id(sender) != owner)):
                self.send_to_telegram("Only the paired owner can use this control in their private Telegram chat. Nothing changed.")
                return
            # Relay callback queries use the same deterministic interaction
            # resolver as typed replies.
            inner_data = dict(inner_data)
            inner_data["text"] = str(inner_data.get("callback_data"))
        msg_id = inner_data.get("message_id")
        workflow_callback = is_callback and str(inner_data["callback_data"]).startswith("wf:")

        # Log raw message data for debugging (especially chat_id)
        chat_id_raw = inner_data.get("chat_id")
        logger.info(
            f"📥 Telegram message received - msg_id: {msg_id}, chat_id: {chat_id_raw}, has_text: {bool(inner_data.get('text'))}, has_media: {bool(inner_data.get('media'))}"
        )

        # 0. A button tap (callback query id) is acted on once, even across a relay
        # replay or an app restart.
        if is_callback and msg_id and not workflow_callback:
            from distr.core.integrations.telegram.seen_callbacks import claim_callback

            if not claim_callback(msg_id):
                logger.info("Skipping duplicate Telegram button tap: %s", msg_id)
                return

        # 1. ID Deduplication
        message_key = (str(chat_id_raw), str(msg_id))
        if not is_callback and msg_id and message_key in self._processed_message_ids:
            logger.debug(f"Skipping duplicate message ID: {msg_id}")
            return
        if msg_id and not is_callback:
            self._processed_message_ids.add(message_key)
            order = getattr(self, "_processed_message_id_order", None)
            if order is not None:
                order.append(message_key)
            if len(self._processed_message_ids) > self._max_processed_cache_size:
                oldest = order.popleft() if order is not None and order else next(iter(self._processed_message_ids))
                self._processed_message_ids.discard(oldest)

        # 2. Content Hash Deduplication

        # Create a hash of the critical content — include message_id to avoid
        # false deduplication of voice notes (which have no text and similar dates)
        content_str = json.dumps([*message_key, inner_data.get('text'), inner_data.get('date'),
                                  (inner_data.get('from') or {}).get('id')], default=str)
        msg_hash = hashlib.md5(content_str.encode()).hexdigest()

        # The workflow resolver claims decisions atomically. Let a relay replay
        # reach it when a previous attempt failed before starting the worker.
        if not workflow_callback:
            if msg_hash in self._processed_message_hashes:
                logger.debug(f"Skipping duplicate message hash: {msg_hash}")
                return
            self._processed_message_hashes.add(msg_hash)
            hash_order = getattr(self, "_processed_message_hash_order", None)
            if hash_order is not None:
                hash_order.append(msg_hash)
            if len(self._processed_message_hashes) > self._max_processed_cache_size:
                oldest_hash = hash_order.popleft() if hash_order is not None and hash_order else next(iter(self._processed_message_hashes))
                self._processed_message_hashes.discard(oldest_hash)

        # 3. Update Chat ID knowledge and detect chat type
        chat_id = inner_data.get("chat_id")
        chat_type = None
        chat_title = None
        chat_type_display = None

        # Check for chat type in various possible locations
        chat_info = inner_data.get("chat", {})
        chat_description = None
        if isinstance(chat_info, dict):
            chat_type = chat_info.get("type")
            # Try multiple fields for title - title is most common for groups
            chat_title = (
                chat_info.get("title")
                or chat_info.get("first_name")  # For private chats
                or chat_info.get("username")
                or chat_info.get("name")
            )  # Alternative field name
            chat_description = (
                chat_info.get("description")
                or chat_info.get("about")
                or chat_info.get("bio")
            )
        else:
            # Try direct fields in inner_data
            chat_type = inner_data.get("chat_type")
            chat_title = (
                inner_data.get("chat_title")
                or inner_data.get("chat_first_name")
                or inner_data.get("chat_username")
                or inner_data.get("chat_name")
            )
            chat_description = (
                inner_data.get("chat_description")
                or inner_data.get("chat_about")
                or inner_data.get("chat_bio")
            )

        # If still no title and this is a group, try to get it from tracked groups
        if (
            not chat_title
            and chat_id
            and isinstance(chat_id, (int, str))
            and str(chat_id).startswith("-")
        ):
            try:
                from distr.core.settings import load_settings_from_db

                settings = load_settings_from_db()
                connected_accounts = settings.get("connected_accounts", [])
                if isinstance(connected_accounts, str):
                    connected_accounts = json.loads(connected_accounts)

                telegram_account = next(
                    (
                        acc
                        for acc in connected_accounts
                        if isinstance(acc, dict) and acc.get("provider") == "telegram"
                    ),
                    None,
                )
                if telegram_account:
                    groups = telegram_account.get("groups", [])
                    chat_id_int = int(chat_id) if isinstance(chat_id, str) else chat_id
                    for group in groups:
                        if (
                            isinstance(group, dict)
                            and group.get("chat_id") == chat_id_int
                        ):
                            existing_title = group.get("title")
                            if (
                                existing_title
                                and existing_title
                                != f"Telegram {group.get('type', 'group')}"
                            ):
                                chat_title = existing_title
                                logger.info(
                                    f"[Telegram] Using tracked group title: {chat_title}"
                                )
                                break
            except Exception as e:
                logger.debug(f"Could not get title from tracked groups: {e}")

        # Log chat type information and store for later use
        if chat_type:
            chat_type_display = {
                "channel": "Channel",
                "group": "Group",
                "supergroup": "Supergroup",
                "private": "Private Chat",
            }.get(chat_type.lower(), chat_type.capitalize())
            logger.info(
                f"Message from Telegram {chat_type_display}"
                + (f": {chat_title}" if chat_title else "")
            )
            # Store the actual chat type (lowercase) for checking
            self.current_chat_type = chat_type.lower()
        else:
            # Try to infer from chat_id (negative IDs are usually groups/channels)
            if chat_id:
                if isinstance(chat_id, (int, str)) and str(chat_id).startswith("-"):
                    chat_type_display = "Group/Channel"
                    self.current_chat_type = "group"  # Assume group for negative IDs
                    logger.info(
                        f"Message from Telegram Group/Channel (inferred from negative chat_id: {chat_id})"
                    )
                else:
                    chat_type_display = "Private"
                    self.current_chat_type = "private"
                    logger.info(
                        f"Message from Telegram Private Chat (inferred from positive chat_id: {chat_id})"
                    )
            else:
                self.current_chat_type = None

        if chat_id:
            # Once paired, never let an unrelated private sender replace the
            # controlling Telegram identity. The relay should enforce this too,
            # but approvals require a local trust boundary.
            if (
                not str(chat_id).startswith("-")
                and getattr(self, "telegram_user_id", None)
                and int(chat_id) != int(self.telegram_user_id)
            ):
                logger.warning(
                    "[Telegram] Rejected private message from unpaired chat_id=%s (paired=%s)",
                    chat_id,
                    self.telegram_user_id,
                )
                return
            # 2026-11-12 outstanding-desktop-A: self.chat_id is the manager's personal
            # (private) chat, used for remote-control links and default sends. A
            # group/supergroup/channel id must never replace it; group messages keep
            # their own chat_id and go through the group-intake path below.
            _is_group_chat = str(chat_id).startswith("-") or str(chat_type or "").lower() in {
                "group", "supergroup", "channel"}
            if not _is_group_chat:
                self.chat_id = chat_id

            # CRITICAL: Set telegram_user_id ONLY for private chats (positive chat_id)
            # This ensures we always send responses to the private chat, not groups
            if isinstance(chat_id, (int, str)) and not str(chat_id).startswith("-"):
                # This is a private chat - set it as telegram_user_id for sending
                chat_id_int = int(chat_id) if isinstance(chat_id, str) else chat_id
                if not self.telegram_user_id or self.telegram_user_id != chat_id_int:
                    self.telegram_user_id = chat_id_int
                    logger.info(
                        f"[Telegram] ✅ Set telegram_user_id to private chat: {self.telegram_user_id}"
                    )
                    # ALWAYS save telegram_user_id when we set it from a private chat message
                    # This ensures it persists across app restarts so we know the last channel to send to
                    logger.info(
                        f"[Telegram] 💾 Saving telegram_user_id to database for persistence: {self.telegram_user_id}"
                    )
                    # Only pass telegram_user_id, not chat_id, to avoid any confusion
                    self._update_stored_connection_data(
                        telegram_user_id=self.telegram_user_id
                    )

            # Track Telegram groups/channels when we receive messages from them
            # DO NOT update stored connection data with group chat_id - it would overwrite the private chat ID
            if chat_type in ("group", "supergroup", "channel") or (
                chat_id
                and isinstance(chat_id, (int, str))
                and str(chat_id).startswith("-")
            ):
                self._track_telegram_group(
                    chat_id, chat_type or "group", chat_title, chat_description
                )

        is_private_message = bool(
            chat_id
            and isinstance(chat_id, (int, str))
            and not str(chat_id).startswith("-")
            and self.current_chat_type == "private"
        )
        is_group_message = self.current_chat_type in {"group", "supergroup", "channel"} or (
            isinstance(chat_id, (int, str)) and str(chat_id).startswith("-")
        )
        callback = str(inner_data.get("callback_data") or "")
        if callback.startswith("initiative-draft:"):
            from distr.core.incoming.telegram_updates import _recipient_id

            owner = _recipient_id(paired_owner)
            sender = _recipient_id((inner_data.get("from") or {}).get("id"))
            if is_private_message and owner and owner == sender == _recipient_id(chat_id):
                self._handle_initiative_draft_button(callback, chat_id, inner_data.get("telegram_message_id"))
            return
        if msg_id and is_private_message:
            # Acknowledge receipt as soon as the local app accepts the message.
            # This covers text, voice notes, and media messages that may return
            # before the normal private-text path below.
            self._mark_message_as_read(msg_id, chat_id=chat_id)

        # Store chat type for later use in print statement
        self._last_chat_type_display = chat_type_display

        # 4. Handle Media
        media = inner_data.get("media")
        media_handled = False
        # Determine input_type: "voice" for voice/audio media, "text" for everything else
        input_type = "text"
        if media:
            media_type = media.get("type")
            logger.info("Received media message (type: %s)", media_type)
            if media_type == "voice":
                input_type = "voice"
                # The relay may already provide a transcript in ``text``. In
                # that case, use it directly and do not start a second local
                # transcription request. Starting both paths can resolve a
                # workflow successfully and then emit a contradictory "agent
                # not ready" warning when the conversational agent is offline.
                if not str(inner_data.get("text") or "").strip():
                    self._handle_voice_message(
                        media.get("download_url"), "voice", message_id=msg_id
                    )
                else:
                    logger.info(
                        "[Telegram] Using relay-provided voice transcript for message %s",
                        msg_id,
                    )
                media_handled = True
            elif media_type == "audio":
                input_type = "voice"
                if not str(inner_data.get("text") or "").strip():
                    self._handle_voice_message(
                        media.get("download_url"), "audio", message_id=msg_id
                    )
                else:
                    logger.info(
                        "[Telegram] Using relay-provided audio transcript for message %s",
                        msg_id,
                    )
                media_handled = True
            elif media_type in ("photo", "document", "video"):
                if is_private_message:
                    self._handle_file_message(
                        media,
                        inner_data.get("caption") or inner_data.get("text"),
                        message_id=msg_id,
                    )
                    return
            else:
                # Unhandled media type (sticker, animation, contact, etc.)
                # Don't silently drop — forward a description to the agent so the
                # message isn't lost. If there's a caption, that becomes the text.
                logger.warning(
                    "[Telegram] Unhandled media type %r — forwarding description to agent",
                    media_type,
                )
                caption_text = inner_data.get("caption") or inner_data.get("text")
                fallback_text = caption_text or f"[Telegram {media_type or 'media'} received]"
                # Inject as text so the agent/emit path below picks it up
                inner_data = dict(inner_data)
                inner_data["text"] = fallback_text

        # 5. Emit to App / Agent
        text = inner_data.get("text")
        media = inner_data.get("media")
        caption = inner_data.get("caption")

        # Skip text emission if media was already forwarded to the agent
        # (the caption is included in the file message)
        if media_handled and not text:
            return
        if media_handled and text and text == caption:
            return  # Caption already forwarded with the file

        # Check for "remote reload" / "remote control" command - send link instead of forwarding to agent
        if text and not is_group_message:
            text_lower = text.lower().strip()

            if _is_remote_reload_request(text_lower):
                chat_id = self._get_chat_id() or getattr(self, "telegram_user_id", None)
                if not chat_id:
                    error_text = "⚠️ Cannot refresh remote control link: chat_id not available yet. Please try again in a moment."
                    self.send_to_telegram(error_text)
                    return
                remote_url, err = self._rotate_remote_channel(
                    chat_id,
                    getattr(self, "telegram_user_id", None),
                )
                if remote_url:
                    response_text = (
                        f"🔄 Remote Control link refreshed (previous link expired immediately):\n{remote_url}\n\n"
                        f"⚠️ Do not share this link. It grants full remote access to your machine "
                        f"(mouse, keyboard, screen). The link expires at midnight UTC or on your next \"remote reload\"."
                    )
                    logger.info("Sending rotated remote control link")
                    self.send_to_telegram(response_text)
                else:
                    error_text = f"⚠️ Could not refresh remote control link: {err or 'relay unavailable'}"
                    logger.warning("Remote channel rotation failed: %s", err)
                    self.send_to_telegram(error_text)
                return

            if _is_remote_control_request(text_lower):
                # Get chat_id for the remote control link
                chat_id = self._get_chat_id() or getattr(self, "telegram_user_id", None)
                if chat_id:
                    hashed = hash_channel_id(chat_id)
                    remote_url = (
                        f"https://decisions.tensology.com/api/remote/?channel={hashed}"
                    )
                    response_text = (
                        f"🔗 Remote Control:\n{remote_url}\n\n"
                        f"⚠️ Do not share this link. It grants full remote access to your machine "
                        f"(mouse, keyboard, screen). The link expires at midnight UTC."
                    )
                    logger.info(
                        "Sending requested remote control link"
                    )
                    self.send_to_telegram(response_text)
                    return
                else:
                    error_text = "⚠️ Cannot generate remote control link: chat_id not available yet. Please try again in a moment."
                    self.send_to_telegram(error_text)
                    return


            try:
                from distr.core.integrations.telegram.telegram_reflex import try_handle_reflex

                topic_id = inner_data.get("message_thread_id")
                reflex = try_handle_reflex(text, chat_id=chat_id, topic_id=topic_id)
                if reflex.handled:
                    self.send_to_telegram(
                        text=reflex.text,
                        audio_file_path=reflex.audio_file_path,
                        screenshot_path=reflex.screenshot_path,
                        document_path=reflex.document_path,
                        reply_markup=reflex.reply_markup,
                    )
                    return
            except Exception as exc:
                logger.debug("[Telegram] Reflex fast-path skipped: %s", exc)

            try:
                from distr.gui.web.routes.dev_approvals import resolve_pending_approval_from_telegram

                dev_approval_reply = resolve_pending_approval_from_telegram(text)
                if dev_approval_reply:
                    self.send_to_telegram(dev_approval_reply)
                    return
            except Exception as exc:
                logger.error("[Telegram] Pending dev approval routing failed: %s", exc, exc_info=True)

            try:
                # Proposals on demand (/proposals or plain English), Accept/Decline
                # buttons, Standard-mode Continue/Check/Send buttons, project
                # round-ups, and "it's not done" follow-ups. Works in every posture.
                from distr.core.initiative.outcome_flow import handle_telegram_text as _initiative_flow_reply

                flow_reply = _initiative_flow_reply(
                    text,
                    chat_id=chat_id if is_private_message else None,
                    telegram_message_id=inner_data.get("telegram_message_id"),
                )
                if flow_reply:
                    if flow_reply.get("ack"):
                        self.send_to_telegram(flow_reply["ack"])
                    if flow_reply.get("suppress"):
                        return
                    token = flow_reply.get("interaction_token")
                    if flow_reply.get("reply_markup"):
                        self.send_to_telegram(
                            flow_reply.get("text") or "Done.",
                            reply_markup=flow_reply["reply_markup"],
                            interaction_token=token,
                        )
                    else:
                        self.send_to_telegram(flow_reply.get("text") or "Done.", interaction_token=token)
                    return
            except Exception as exc:
                logger.error("[Telegram] Initiative flow routing failed: %s", exc, exc_info=True)

            try:
                from distr.core.tensology_client import handle_proposal_decision_reply

                proposal_reply = handle_proposal_decision_reply(text, source="telegram", telegram_chat_id=chat_id if is_private_message else None)
                if proposal_reply:
                    self.send_to_telegram(proposal_reply)
                    return
            except Exception as exc:
                logger.error("[Telegram] Proposal decision routing failed: %s", exc, exc_info=True)

            try:
                from distr.core.kanban.whatsapp_intake_approval import handle_telegram_reply as handle_wa_intake_reply

                wa_intake = handle_wa_intake_reply(text, chat_id=chat_id)
                if wa_intake:
                    self.send_to_telegram(
                        wa_intake.get("text") or "WhatsApp intake updated.",
                        reply_markup=wa_intake.get("reply_markup"),
                    )
                    return
            except Exception as exc:
                logger.error("[Telegram] WhatsApp intake approval routing failed: %s", exc, exc_info=True)

            try:
                from distr.core.kanban.whatsapp_work_lifecycle import handle_telegram_reply

                whatsapp_review = handle_telegram_reply(text, chat_id=chat_id)
                if whatsapp_review:
                    self.send_to_telegram(
                        whatsapp_review.get("text") or "WhatsApp draft updated.",
                        reply_markup=whatsapp_review.get("reply_markup"),
                    )
                    return
            except Exception as exc:
                logger.error("[Telegram] WhatsApp reply review routing failed: %s", exc, exc_info=True)

            try:
                from distr.core.kanban.jira_intake import handle_jira_intake_telegram_reply
                from distr.core.kanban.jira_work_lifecycle import handle_telegram_jira_reply

                jira_intake = handle_jira_intake_telegram_reply(text, chat_id=chat_id)
                if jira_intake:
                    self.send_to_telegram(
                        jira_intake.get("text") or "Jira intake updated.",
                        reply_markup=jira_intake.get("reply_markup"),
                    )
                    return

                jira_review = handle_telegram_jira_reply(text, chat_id=chat_id)
                if jira_review:
                    self.send_to_telegram(
                        jira_review.get("text") or "Jira review updated.",
                        reply_markup=jira_review.get("reply_markup"),
                    )
                    return
            except Exception as exc:
                logger.error("[Telegram] Jira intake/review routing failed: %s", exc, exc_info=True)

            try:
                from distr.core.workflow.interactions import (
                    handle_telegram_workflow_reply,
                    workflow_reply_message,
                )

                workflow_reply = handle_telegram_workflow_reply(
                    text,
                    chat_id=chat_id,
                    resolver_id=str(inner_data.get("from", {}).get("id") or chat_id or ""),
                    source=(
                        "telegram_callback"
                        if inner_data.get("callback_data")
                        else "telegram_text"
                    ),
                    background=True,
                )
                if workflow_reply:
                    if workflow_reply.get("idempotent"):
                        return
                    if is_callback and workflow_reply.get("status_code") == 503:
                        self.send_to_telegram(workflow_reply_message(workflow_reply))
                        return
                    if is_callback:
                        from distr.core.initiative.outcome_flow import _reply_on_card
                        from distr.core.workflow import interactions
                        from sqlalchemy import text as sql_text

                        token = text.split(":")[1] if text.startswith("wf:") else ""
                        mid = inner_data.get("telegram_message_id")
                        if not mid and token:
                            with interactions.engine.connect() as conn:
                                mid = conn.execute(sql_text(
                                    "SELECT telegram_message_id FROM workflow_interactions "
                                    "WHERE token=:token AND telegram_chat_id=:chat"
                                ), {"token": token, "chat": str(chat_id)}).scalar()
                        reply = _reply_on_card(workflow_reply_message(workflow_reply), message_id=mid, chat_id=chat_id)
                        if not reply.get("suppress"):
                            self.send_to_telegram(reply["text"])
                    else:
                        self.send_to_telegram(workflow_reply_message(workflow_reply))
                    return
            except Exception as exc:
                logger.error("[Telegram] Workflow interaction routing failed: %s", exc, exc_info=True)

            if is_callback:
                self.send_to_telegram('This control is no longer available. Review the current message before trying again.')
                return

            if self._handle_initiative_draft_command(text_lower):
                return

            try:
                from distr.core.integrations.telegram.project_control import handle_project_control_message

                if handle_project_control_message(self, text):
                    return
            except Exception as exc:
                logger.error("[Telegram] Project control command failed: %s", exc, exc_info=True)
                self.send_to_telegram("I couldn't complete that project command. Please check the project's current state before trying again.")
                return

            try:
                from distr.core.delegated_workflow.continuation import handle_delegated_continuation_message

                if handle_delegated_continuation_message(self, text):
                    return
            except Exception as exc:
                logger.error("[Telegram] Delegated continuation failed: %s", exc, exc_info=True)
                self.send_to_telegram("I couldn't continue that work. Please check the run before trying again.")
                return

            # Detect mode-switch intent and persist to Settings_Store
            from distr.core.integrations.telegram.response_format import detect_mode_switch_intent
            from distr.core.services.settings_service import update_setting

            mode_intent = detect_mode_switch_intent(text)
            if mode_intent == "text_only":
                update_setting("telegram_text_only_override", True)
                update_setting("telegram_auto_match_mode", True)
                logger.info(
                    "[Telegram] ✅ Detected text-only intent — persisted telegram_text_only_override=True"
                )
            elif mode_intent in ("voice", "auto"):
                # Mirror mode: voice notes get voice, typed messages get text.
                update_setting("telegram_text_only_override", False)
                update_setting("telegram_auto_match_mode", True)
                logger.info(
                    "[Telegram] ✅ Detected %s intent — persisted mirror mode "
                    "(text_only_override=False, auto_match=True)",
                    mode_intent,
                )

        # Always log incoming messages for visibility with chat_id
        try:
            from distr.core.notification_routing import record_surface_activity

            record_surface_activity("telegram")
        except Exception:
            pass

        # Always log incoming messages for visibility with chat_id
        chat_id_str = f" (chat_id: {chat_id})" if chat_id else " (no chat_id)"
        logger.info(
            f"📩 Processing Telegram message{chat_id_str}: {text[:50] if text else '(media check)'}..."
        )

        # Determine source for display
        source_info = ""
        if hasattr(self, "_last_chat_type_display") and self._last_chat_type_display:
            source_info = f" [{self._last_chat_type_display}]"
        elif chat_id:
            if isinstance(chat_id, (int, str)) and str(chat_id).startswith("-"):
                source_info = " [Group/Channel]"
            else:
                source_info = " [Private]"

        # Log incoming messages so we can see all Telegram activity with chat_id
        chat_id_display = f" chat_id={chat_id}" if chat_id else " (no chat_id)"
        logger.info(
            "[Telegram] Received%s%s: %s",
            source_info,
            chat_id_display,
            text if text else "(media check)",
        )

        if is_group_message:
            # Check if message has any content - skip truly empty messages
            # Note: text, media, and caption are already extracted above (line 665-667)
            has_content = bool(text) or bool(media) or bool(caption)

            if not has_content:
                logger.debug(
                    f"[Telegram] ⏭️ Skipping empty group message (no text, media, or caption) - msg_id: {msg_id}, chat_id: {chat_id}"
                )
                # Still track the group, but don't store the empty message
                if chat_id:
                    chat_info_dict = (
                        inner_data.get("chat", {})
                        if isinstance(inner_data.get("chat"), dict)
                        else {}
                    )
                    chat_title = None
                    if isinstance(chat_info_dict, dict):
                        chat_title = (
                            chat_info_dict.get("title")
                            or chat_info_dict.get("first_name")
                            or chat_info_dict.get("username")
                            or chat_info_dict.get("name")
                        )
                    else:
                        chat_title = (
                            inner_data.get("chat_title")
                            or inner_data.get("chat_first_name")
                            or inner_data.get("chat_username")
                            or inner_data.get("chat_name")
                        )
                    chat_description = None
                    if isinstance(chat_info_dict, dict):
                        chat_description = (
                            chat_info_dict.get("description")
                            or chat_info_dict.get("about")
                            or chat_info_dict.get("bio")
                        )
                    else:
                        chat_description = (
                            inner_data.get("chat_description")
                            or inner_data.get("chat_about")
                            or inner_data.get("chat_bio")
                        )
                    self._track_telegram_group(
                        chat_id, chat_type or "group", chat_title, chat_description
                    )
                return  # Don't store empty messages

            # Store group/channel messages for later processing - don't act on them immediately
            logger.info(
                f"[Telegram] 📦 Storing group/channel message for later processing (chat_id: {chat_id}, type: {chat_type})"
            )

            # Extract comprehensive metadata from Telegram message
            from_user = inner_data.get("from", {})
            chat_info_dict = (
                inner_data.get("chat", {})
                if isinstance(inner_data.get("chat"), dict)
                else {}
            )

            # Store the message with comprehensive metadata (in-memory for quick access)
            stored_message = {
                "message_id": msg_id,
                "chat_id": chat_id,
                "chat_type": chat_type,
                "chat_title": chat_title,
                "chat_description": chat_description,
                "chat_username": chat_info_dict.get("username")
                or inner_data.get("chat_username"),
                "text": text,
                "media": media,
                "from": {
                    "id": from_user.get("id"),
                    "is_bot": from_user.get("is_bot", False),
                    "first_name": from_user.get("first_name"),
                    "last_name": from_user.get("last_name"),
                    "username": from_user.get("username"),
                    "language_code": from_user.get("language_code"),
                },
                "date": inner_data.get("date"),
                "edit_date": inner_data.get("edit_date"),
                "reply_to_message_id": inner_data.get("reply_to_message_id"),
                "forward_from": inner_data.get("forward_from"),
                "forward_from_chat": inner_data.get("forward_from_chat"),
                "forward_from_message_id": inner_data.get("forward_from_message_id"),
                "entities": inner_data.get(
                    "entities"
                ),  # Text entities (mentions, hashtags, etc.)
                "caption": inner_data.get("caption"),  # Caption for media
                "timestamp": datetime.utcnow().isoformat(),
                "raw_data": inner_data,  # Store full raw data for later processing
            }

            # CRITICAL: Also persist to database for access when app is not running
            try:
                from distr.core.db import get_session

                # Import TelegramGroupMessage - this ensures the table exists
                from distr.core.db import TelegramGroupMessage

                with get_session() as session:
                    # Check if message already exists (deduplication)
                    existing = (
                        session.query(TelegramGroupMessage)
                        .filter_by(telegram_message_id=msg_id, chat_id=str(chat_id))
                        .first()
                    )

                    if not existing:
                        # Prepare data for database storage
                        sender_data_json = json.dumps(
                            {
                                "id": from_user.get("id"),
                                "is_bot": from_user.get("is_bot", False),
                                "first_name": from_user.get("first_name"),
                                "last_name": from_user.get("last_name"),
                                "username": from_user.get("username"),
                                "language_code": from_user.get("language_code"),
                            }
                        )

                        media_data_json = json.dumps(media) if media else None
                        forward_from_json = (
                            json.dumps(inner_data.get("forward_from"))
                            if inner_data.get("forward_from")
                            else None
                        )
                        forward_from_chat_json = (
                            json.dumps(inner_data.get("forward_from_chat"))
                            if inner_data.get("forward_from_chat")
                            else None
                        )
                        entities_json = (
                            json.dumps(inner_data.get("entities"))
                            if inner_data.get("entities")
                            else None
                        )
                        raw_data_json = json.dumps(inner_data)

                        # Ensure we have a title - use fallback if needed
                        final_chat_title = chat_title
                        if not final_chat_title:
                            # Try to get from tracked groups one more time
                            try:
                                from distr.core.settings import (
                                    load_settings_from_db,
                                )

                                settings = load_settings_from_db()
                                connected_accounts = settings.get(
                                    "connected_accounts", []
                                )
                                if isinstance(connected_accounts, str):
                                    connected_accounts = json.loads(connected_accounts)
                                telegram_account = next(
                                    (
                                        acc
                                        for acc in connected_accounts
                                        if isinstance(acc, dict)
                                        and acc.get("provider") == "telegram"
                                    ),
                                    None,
                                )
                                if telegram_account:
                                    groups = telegram_account.get("groups", [])
                                    chat_id_int = (
                                        int(chat_id)
                                        if isinstance(chat_id, str)
                                        else chat_id
                                    )
                                    for group in groups:
                                        if (
                                            isinstance(group, dict)
                                            and group.get("chat_id") == chat_id_int
                                        ):
                                            existing_title = group.get("title")
                                            if existing_title:
                                                final_chat_title = existing_title
                                                break
                            except Exception:
                                pass

                        # Last resort fallback
                        if not final_chat_title:
                            final_chat_title = f"Telegram {chat_type or 'group'}"
                            logger.warning(
                                f"[Telegram] No title found for group {chat_id}, using fallback: {final_chat_title}"
                            )

                        db_message = TelegramGroupMessage(
                            telegram_message_id=msg_id,
                            chat_id=str(chat_id),
                            chat_type=chat_type,
                            chat_title=final_chat_title,
                            chat_username=chat_info_dict.get("username")
                            or inner_data.get("chat_username"),
                            chat_description=chat_description,
                            text=text,
                            caption=inner_data.get("caption"),
                            media_type=media.get("type") if media else None,
                            media_data=media_data_json,
                            sender_data=sender_data_json,
                            telegram_date=inner_data.get("date"),
                            edit_date=inner_data.get("edit_date"),
                            reply_to_message_id=inner_data.get("reply_to_message_id"),
                            forward_from=forward_from_json,
                            forward_from_chat=forward_from_chat_json,
                            entities=entities_json,
                            raw_data=raw_data_json,
                            processed=False,
                        )
                        session.add(db_message)
                        session.commit()
                        # Log sender info for debugging
                        sender_name = (
                            f"{from_user.get('first_name', '')} {from_user.get('last_name', '')}".strip()
                            or from_user.get("username", "")
                            or f"User {from_user.get('id', 'Unknown')}"
                        )
                        logger.info(
                            f"[Telegram] ✅ Persisted group message to database (ID: {db_message.id}, chat_id: {chat_id}, group: {final_chat_title}, sender: {sender_name}, text: {text[:50] if text else 'media'})"
                        )
                    else:
                        logger.debug(
                            f"[Telegram] Message {msg_id} already exists in database, skipping"
                        )
                        return
            except Exception as e:
                logger.error(
                    f"[Telegram] ❌ Failed to persist group message to database: {e}",
                    exc_info=True,
                )
                import traceback

                traceback.print_exc()
                # Don't fail the whole operation if DB save fails - in-memory storage still works

            try:
                self._group_message_queue.put_nowait(stored_message)
            except queue.Full:
                logger.warning("[Telegram] Group message queue is full, dropping message %s", msg_id)

            self._group_messages_storage.append(stored_message)
            if len(self._group_messages_storage) > self._max_stored_group_messages:
                self._group_messages_storage.pop(0)

            # Third-party chats: never the owner's channel and never commands. Only an explicitly
            # linked group with complete provenance may lead to a (single, ask-first) heads-up.
            try:
                from distr.core.integrations.telegram.third_party_intake import handle_group_inbound

                handle_group_inbound(inner_data, paired_user_id=getattr(self, "telegram_user_id", None))
            except Exception:
                logger.debug("[Telegram] Third-party intake skipped", exc_info=True)

            # Emit raw signal for any direct listeners (but don't forward to agent)
            self.message_received.emit(inner_data)

            logger.info(
                f"[Telegram] ✅ Stored group message (in-memory: {len(self._group_messages_storage)}, also persisted to DB)"
            )
            return  # Don't process further - just store and return

        # Only process messages from private chats
        # Emit raw signal for any direct listeners
        self.message_received.emit(inner_data)

        # ── Batch text messages before forwarding to agent ──
        # Instead of emitting each message immediately, buffer them.
        # After 3 seconds of silence the batch is flushed as one combined message.
        if text:
            self._enqueue_telegram_batch(str(text), input_type=input_type, source_message_id=msg_id)
            logger.info(
                "[Telegram] 📥 Buffered message (%d in batch): '%s' (chat_id: %s)",
                len(self._telegram_batch_buffer), text[:50], chat_id,
            )

    def _handle_initiative_draft_button(self, callback: str, chat_id, message_id) -> None:
        from distr.core.initiative.draft_queue import DraftQueue

        match = re.fullmatch(
            r"initiative-draft:(approve|reject):([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})", callback
        )
        if not match:
            return
        decision, draft_id = match.groups()
        from distr.core.initiative.outcome_flow import get_flow, record_card_message

        record_card_message(f"initiative-draft:{draft_id}", message_id, chat_id)
        flow = get_flow(f"initiative-draft:{draft_id}") or {}
        ids = flow.get("telegram_message_ids") or []
        message_id = message_id or (ids[-1] if ids else None)
        queue_obj = DraftQueue()
        queue_obj.expire_old()
        if queue_obj.get_by_id(draft_id) is None:
            if message_id and self.edit_telegram_message(
                "That approval is no longer pending.", message_id=message_id, chat_id=chat_id,
                reply_markup={"inline_keyboard": []},
            ):
                return
            self.send_to_telegram("That approval is no longer pending.")
            return
        self._apply_initiative_draft_decision(queue_obj, draft_id, decision, card=(chat_id, message_id))

    def _handle_initiative_draft_command(self, text_lower: str) -> bool:
        """Approve/reject/read Initiative drafts from Telegram private chat."""
        try:
            from distr.core.initiative.draft_queue import DraftQueue
            from distr.core.initiative.voice_commands import (
                match_draft_decision,
                match_draft_decision_for_id,
                match_read_draft_by_id_request,
                resolve_draft_entry_by_voice_id,
                wants_pending_draft_readout,
            )

            queue_obj = DraftQueue()
            queue_obj.expire_old()
            entries = queue_obj.get_all()
            if not entries:
                if wants_pending_draft_readout(text_lower):
                    self.send_to_telegram("No Initiative actions are waiting for approval.")
                    return True
                return False

            orchestrator_handled = self._handle_orchestrator_triage_reply(queue_obj, entries, text_lower)
            if orchestrator_handled:
                return True

            read_token = match_read_draft_by_id_request(text_lower)
            if read_token or wants_pending_draft_readout(text_lower):
                entry = entries[0]
                if read_token:
                    resolved, state = resolve_draft_entry_by_voice_id(read_token, entries)
                    if state == "ambiguous":
                        self.send_to_telegram("That draft id matches more than one pending action. Send a longer id prefix.")
                        return True
                    if resolved:
                        entry = resolved
                self.send_to_telegram(
                    f"Pending approval: {entry.description}\n\n"
                    f"Reply approve {entry.id[:8]} or reject {entry.id[:8]}. You can also manage it in the app."
                )
                return True

            matched = match_draft_decision_for_id(text_lower)
            if matched:
                decision, token = matched
                entry, state = resolve_draft_entry_by_voice_id(token, entries)
                if state == "ambiguous":
                    self.send_to_telegram("That draft id matches more than one pending action. Send a longer id prefix.")
                    return True
                if not entry:
                    self.send_to_telegram("I could not find that pending Initiative action.")
                    return True
                return self._apply_initiative_draft_decision(queue_obj, entry.id, decision)

            decision = match_draft_decision(text_lower)
            if decision:
                if len(entries) > 1:
                    summary = "\n".join(f"- {e.id[:8]}: {e.description[:90]}" for e in entries[:5])
                    self.send_to_telegram(
                        "There is more than one pending Initiative action. Reply with "
                        f"'approve {entries[0].id[:8]}' or 'reject {entries[0].id[:8]}'.\n\n{summary}"
                    )
                    return True
                return self._apply_initiative_draft_decision(queue_obj, entries[0].id, decision)
        except Exception as exc:
            logger.error("[Telegram] Initiative draft command failed: %s", exc, exc_info=True)
            self.send_to_telegram("I couldn't confirm that decision. Please check the pending action before trying again.")
            return True
        return False

    def _apply_initiative_draft_decision(self, queue_obj, draft_id: str, decision: str, *, card=None) -> bool:
        def notify(text, *, settled=False):
            if card and card[1] and hasattr(self, "edit_telegram_message"):
                from distr.core.initiative.outcome_flow import get_flow

                flow = get_flow(f"initiative-draft:{draft_id}") or {}
                if settled and str(card[1]) in (flow.get("edited_cards") or {}):
                    return
                if self.edit_telegram_message(text, chat_id=card[0], message_id=card[1],
                                              reply_markup={"inline_keyboard": []}):
                    return
            self.send_to_telegram(text)

        if decision == "approve":
            # A Telegram acceptance must not run an action whose ticket has since closed.
            entry = queue_obj.get_by_id(draft_id) if hasattr(queue_obj, "get_by_id") else None
            try:
                from distr.core.initiative.approval_notice import draft_stale_reason

                reason = draft_stale_reason(entry) if entry is not None else ""
            except Exception:
                reason = ""
            if reason:
                removed = queue_obj.remove(draft_id) if hasattr(queue_obj, "remove") else False
                notify(
                    f"That Initiative action is stale ({reason}), so I did not run it."
                    + (" Removed it from the queue." if removed else ""), settled=True)
                return True
            from distr.core.initiative.draft_execute import approve_draft_in_queue

            def _runner() -> None:
                try:
                    ok = approve_draft_in_queue(queue_obj, draft_id)
                    notify(
                        "Approved. The Initiative action was accepted."
                        if ok else
                        "I could not execute that Initiative action. It is still pending if execution failed.",
                        settled=ok,
                    )
                except Exception as exc:
                    logger.error(
                        "[Telegram] Failed to execute initiative draft %s: %s",
                        draft_id,
                        exc,
                        exc_info=True,
                    )
                    notify(
                        f"I could not execute that Initiative action yet: {exc}"
                    )

            thread = threading.Thread(target=_runner, daemon=True)
            thread.start()
            return True
        removed = queue_obj.reject(draft_id) if hasattr(queue_obj, "reject") else queue_obj.remove(draft_id)
        notify("Declined and removed from the Initiative queue." if removed else "That pending action was not found.",
               settled=removed)
        return True

    def _handle_orchestrator_triage_reply(self, queue_obj, entries, text_lower: str) -> bool:
        """Make work-scan approvals conversational instead of ID-first."""
        import re

        orchestrator_entries = [
            e for e in entries
            if e.action_type == "orchestrator_triage_candidate"
        ]
        if not orchestrator_entries:
            return False

        def _pending_items_phrase(count: int) -> str:
            noun = "pending item" if int(count or 0) == 1 else "pending items"
            return f"{int(count or 0)} {noun}"

        def _decision_word(text: str) -> str | None:
            if re.search(
                r"\b(approve|approved|yes|yep|correct|go ahead|execute|executed|do it|create it|make it|turn it into|ticket it)\b",
                text,
            ):
                return "approve"
            if re.search(r"\b(reject|rejected|no|nope|ignore|dismiss|skip|not now)\b", text):
                return "reject"
            return None

        from distr.core.initiative.approval_notice import approve_all_preview, draft_stale_reason

        def _triage_items() -> list[dict]:
            return [{"kind": "draft", "ref": entry.id, "title": entry.description,
                     "at": 0.0} for entry in orchestrator_entries if not draft_stale_reason(entry)]

        decision = _decision_word(text_lower)
        if not decision:
            if re.search(
                r"\b(what|show|read|list).*\b(hermes|orchestrator|standup|triage|decision|approval|pending|work)\b",
                text_lower,
            ):
                self.send_to_telegram(self._format_orchestrator_triage_entries(orchestrator_entries))
                return True
            return False

        idx = 0
        numbered = re.search(r"\b(?:approve|reject|yes|no|ignore|skip)\s+(\d{1,2})\b", text_lower)
        if numbered:
            idx = max(0, int(numbered.group(1)) - 1)
        elif re.search(r"\b(all|everything)\b", text_lower):
            if decision == "approve":
                # "approve all" is never an approval: list each item and the exact single-ticket phrase.
                # Nothing is dispatched from here; a later "approve <id>" goes through the one-key path.
                self.send_to_telegram(approve_all_preview(items=_triage_items())["text"])
                return True
            acted = 0
            for entry in list(orchestrator_entries):
                if queue_obj.remove(entry.id):
                    acted += 1
            self.send_to_telegram(f"Rejected {_pending_items_phrase(acted)}.")
            return True

        if idx >= len(orchestrator_entries):
            self.send_to_telegram(
                f"I only have {_pending_items_phrase(len(orchestrator_entries))} waiting. "
                "Reply 'show pending items' to see them."
            )
            return True

        entry = orchestrator_entries[idx]
        if len(orchestrator_entries) > 1 and not numbered:
            # The check-in message asks for a conversational reply. Treat a plain
            # approve/reject as the first/current pending item, then explain.
            prefix = "I’ll apply that to the first pending item."
        else:
            prefix = ""

        if decision == "approve":
            ok = self._approve_orchestrator_triage_entry(queue_obj, entry)
            self.send_to_telegram(
                f"{prefix + ' ' if prefix else ''}Approved: {entry.description}"
                if ok else
                f"{prefix + ' ' if prefix else ''}I could not approve that item. It may still be pending."
            )
            return True

        removed = queue_obj.remove(entry.id)
        self.send_to_telegram(
            f"{prefix + ' ' if prefix else ''}Rejected: {entry.description}"
            if removed else
            "That pending item was not found."
        )
        return True

    def _approve_orchestrator_triage_entry(self, queue_obj, entry) -> bool:
        from distr.core.initiative.draft_execute import approve_draft_in_queue

        return bool(approve_draft_in_queue(queue_obj, entry.id))

    def _format_orchestrator_triage_entries(self, entries) -> str:
        lines = ["Pending items:"]
        for i, entry in enumerate(entries[:8], start=1):
            lines.append(f"{i}. {entry.description}")
        lines.append("\nReply approve 1, reject 1, approve all, or tell me what to turn into tickets.")
        return "\n".join(lines)

    def attach_flight_ticker(self, topic_map: Optional[Dict[str, Any]] = None):
        """Attach a live-editing TelegramFlightTicker to the global FlightPlanManager."""
        from distr.core.agent.services.live.flight_plan import flight_plan_manager
        from distr.core.integrations.telegram.flight_ticker import TelegramFlightTicker

        def _send(text, *, reply_markup=None, message_thread_id=None):
            _ = message_thread_id
            return self.send_to_telegram(text=text, reply_markup=reply_markup)

        def _edit(text, *, message_id, reply_markup=None):
            return self.edit_telegram_message(text, message_id=message_id, reply_markup=reply_markup)

        ticker = TelegramFlightTicker(send_fn=_send, edit_fn=_edit, topic_map=topic_map)
        flight_plan_manager.register_status_listener("telegram_live_ticker", ticker.on_plan_status)
        self._flight_ticker = ticker
        return ticker

    def should_respond_in_group(
        self,
        group_key: str,
        *,
        agent_id: str,
        incoming_text: str,
        incoming_is_agent: bool,
        directly_mentioned: bool = False,
        proposed_reply: str = "",
    ):
        """Evaluate anti-loop and discernment rules before an agent speaks in a Telegram group."""
        from distr.core.integrations.telegram.group_discernment import telegram_group_discernment

        return telegram_group_discernment.should_agent_respond(
            group_key,
            agent_id=agent_id,
            incoming_text=incoming_text,
            incoming_is_agent=incoming_is_agent,
            directly_mentioned=directly_mentioned,
            proposed_reply=proposed_reply,
        )

    def select_group_agents_for_message(
        self,
        group_key: str,
        *,
        incoming_text: str,
        sender_id: str,
        sender_name: str,
        incoming_is_agent: bool,
        seats,
        proposed_replies=None,
    ):
        """Select 1-2 relevant specialist seats for a Telegram group message with anti-loop discernment."""
        from distr.core.integrations.telegram.group_orchestrator import group_orchestrator

        return group_orchestrator.select_responding_seats(
            group_key,
            incoming_text=incoming_text,
            sender_id=sender_id,
            sender_name=sender_name,
            incoming_is_agent=incoming_is_agent,
            seats=seats,
            proposed_replies=proposed_replies,
        )

    def resolve_bound_project_for_message(self, chat_id: Any, topic_id: Any = None):
        """Return the ``TopicBinding`` for a Telegram chat/topic if bound, else None."""
        from distr.core.integrations.telegram.topic_project_router import topic_project_router

        return topic_project_router.resolve_binding(chat_id, topic_id)

    def _track_telegram_group(
        self,
        chat_id: int,
        chat_type: str,
        chat_title: Optional[str],
        chat_description: Optional[str] = None,
    ):
        """
        Track Telegram groups/channels that the bot receives messages from.
        Stores them in connected_accounts for use in Trello ticket dialog.
        """
        try:
            from distr.core.settings import (
                load_settings_from_db,
                save_settings_to_db,
            )

            settings = load_settings_from_db()
            connected_accounts = settings.get("connected_accounts", [])

            if not isinstance(connected_accounts, list):
                connected_accounts = []

            # Find or create Telegram account entry
            telegram_account = None
            for account in connected_accounts:
                if isinstance(account, dict) and account.get("provider") == "telegram":
                    telegram_account = account
                    break

            if not telegram_account:
                telegram_account = {"provider": "telegram"}
                connected_accounts.append(telegram_account)

            # Get or create groups list
            groups = telegram_account.get("groups", [])
            if not isinstance(groups, list):
                groups = []

            # Check if this group is already tracked
            chat_id_int = int(chat_id) if isinstance(chat_id, str) else chat_id
            existing_group = None
            for group in groups:
                if isinstance(group, dict) and group.get("chat_id") == chat_id_int:
                    existing_group = group
                    break

            # Update or add group
            group_data = {
                "chat_id": chat_id_int,
                "type": chat_type,
                "title": chat_title or f"Telegram {chat_type}",
                "first_seen": existing_group.get("first_seen")
                if existing_group
                else datetime.utcnow().isoformat(),
            }

            # Add description if provided (only update if we have new description and existing one is empty)
            if chat_description:
                if not existing_group or not existing_group.get("description"):
                    group_data["description"] = chat_description
                elif existing_group.get("description"):
                    # Keep existing description if we already have one
                    group_data["description"] = existing_group.get("description")

            if existing_group:
                # Update existing group
                existing_group.update(group_data)
                logger.debug(
                    f"[Telegram] Updated tracked group: {chat_id_int} ({chat_type})"
                )
            else:
                # Add new group
                groups.append(group_data)
                telegram_account["groups"] = groups
                logger.info(
                    f"[Telegram] ✅ Tracked new Telegram group: {chat_id_int} ({chat_type}) - {chat_title or 'No title'}"
                )

            # Save updated settings
            settings["connected_accounts"] = connected_accounts
            save_settings_to_db(settings)

        except Exception as e:
            logger.warning(f"Could not track Telegram group: {e}", exc_info=True)

    # ── Telegram message batching ─────────────────────────────────────────

    def _flush_telegram_batch(self):
        """Flush the buffered Telegram messages as a single combined message to the agent.

        Called by the batch timer after BATCH_DELAY_MS of silence.
        If only one message is in the buffer it is sent as-is.
        Multiple messages are joined with newlines so the agent sees the full thread.
        """
        if not self._telegram_batch_buffer:
            # A caption-less attachment parked earlier: flush it on its own so the
            # agent still engages with it instead of never responding.
            parked = self._take_pending_telegram_files(
                str(getattr(self, "_telegram_batch_thread_id", None))
            )
            if not parked:
                return
            for file in parked:
                self._enqueue_telegram_file(file)

        chat_id = str(getattr(self, "_telegram_batch_thread_id", None))
        owner = getattr(self, "telegram_user_id", None)
        if owner is not None and chat_id != str(owner):
            self._telegram_batch_buffer.clear()
            self._telegram_file_wait_deadline = None
            return
        now = time.monotonic()
        downloads = getattr(self, "_telegram_file_downloads", set())
        waiting = sorted(
            (file for file in downloads if file.chat_id == chat_id
             and now - file.received_at <= _TELEGRAM_FILE_CONTEXT_SECONDS),
            key=lambda file: file.received_at,
        )
        deadline = getattr(self, "_telegram_file_wait_deadline", None)
        if waiting:
            if deadline is None:
                deadline = self._telegram_file_wait_deadline = now + _TELEGRAM_FILE_WAIT_SECONDS
            if now < deadline:
                self._telegram_batch_timer.start(int((deadline - now) * 1000) + 1)
                return
            for file in waiting:
                downloads.remove(file)
                self._enqueue_telegram_file(file)
        self._telegram_file_wait_deadline = None

        # Collect all buffered items
        items = list(self._telegram_batch_buffer)
        self._telegram_batch_buffer.clear()

        # Separate text messages and media messages
        texts = []
        image_paths = []
        downloaded_files = {}
        missing_files = []
        input_type = "text"  # default; last voice item wins
        source_message_ids = []
        source_messages = []
        for item in items:
            text, _, img_path = item[:3]
            # Extract input_type from 4-element tuples (new format)
            item_input_type = item[3] if len(item) > 3 else "text"
            item_source_message_id = item[4] if len(item) > 4 else None
            downloaded = item[5] if len(item) > 5 else None
            if text:
                texts.append(text)
            if img_path:
                image_paths.append(img_path)
                try:
                    from distr.core.agent.tools.vision.image_generator import remember_image_context
                    remember_image_context(uploaded_path=img_path, clear_generated=True)
                except Exception:
                    pass
            if downloaded is not None:
                if downloaded.path:
                    downloaded_files[downloaded.path] = downloaded
                    try:
                        from distr.core.agent.tools.vision.image_generator import is_image_file, remember_image_context
                        if is_image_file(downloaded.path):
                            remember_image_context(uploaded_path=downloaded.path, clear_generated=True)
                    except Exception:
                        pass
                else:
                    missing_files.append(downloaded.name)
            if item_input_type == "voice":
                input_type = "voice"
            if item_source_message_id:
                source_message_ids.append(str(item_source_message_id))
                source_message = {
                    "message_id": str(item_source_message_id),
                    "text": text or "",
                    "input_type": item_input_type,
                }
                if source_message not in source_messages:
                    source_messages.append(source_message)
        try:
            from distr.core.initiative.arrival import record_user_activity

            record_user_activity()
        except Exception:
            pass

        combined = "\n".join(texts) if texts else ""
        has_media = bool(image_paths) or bool(downloaded_files)
        if not combined and not has_media:
            return
        source_message_id = _canonical_batch_source_message_id(source_message_ids)
        telegram_thread_id = getattr(self, "_telegram_batch_thread_id", None)
        telegram_source = {
            "thread_id": str(telegram_thread_id or ""),
            "batch_id": source_message_id,
            "message_ids": list(dict.fromkeys(source_message_ids)),
            "source_messages": source_messages,
        }
        media_warning = ""
        if missing_files:
            names = ", ".join(dict.fromkeys(missing_files))
            media_warning = f"Could not include {names}. Please resend any file the request needs."

        # Store input_type on the instance so downstream consumers
        # (event handlers, LLM service) can read it when building the
        # send_to_telegram event data dict.
        self._current_input_type = input_type

        try:
            # Text callbacks are handled before batching; voice notes only become
            # actionable after transcription, so resolve pending approvals here.
            if input_type == "voice":
                voice_chat_id = getattr(self, "_telegram_batch_thread_id", None)
                try:
                    from distr.gui.web.routes.dev_approvals import resolve_pending_approval_from_telegram

                    dev_approval_reply = resolve_pending_approval_from_telegram(combined)
                    if dev_approval_reply:
                        self._stop_typing_loop()
                        self.send_to_telegram(dev_approval_reply)
                        return
                except Exception as exc:
                    logger.error("[Telegram] Voice pending dev approval routing failed: %s", exc, exc_info=True)
                try:
                    # A spoken answer to "What should I change?" belongs to the held client draft.
                    # Typed text already reaches this through handle_telegram_text; spoken text did not.
                    from distr.core.initiative.outcome_flow import handle_pending_rework

                    if handle_pending_rework(
                        combined, chat_id=voice_chat_id, telegram_message_id=source_message_id, source="voice",
                    ):
                        return
                except Exception as exc:
                    logger.error("[Telegram] Voice rework routing failed: %s", exc, exc_info=True)
                try:
                    from distr.core.kanban.whatsapp_intake_approval import (
                        handle_telegram_reply as handle_wa_intake_reply,
                    )

                    wa_intake = handle_wa_intake_reply(combined, chat_id=voice_chat_id)
                    if wa_intake:
                        self._stop_typing_loop()
                        self.send_to_telegram(
                            wa_intake.get("text") or "WhatsApp intake updated.",
                            reply_markup=wa_intake.get("reply_markup"),
                        )
                        return
                except Exception as exc:
                    logger.error(
                        "[Telegram] Voice WhatsApp intake approval routing failed: %s",
                        exc,
                        exc_info=True,
                    )
                try:
                    from distr.core.kanban.whatsapp_work_lifecycle import handle_telegram_reply

                    whatsapp_review = handle_telegram_reply(combined, chat_id=voice_chat_id)
                    if whatsapp_review:
                        self._stop_typing_loop()
                        self.send_to_telegram(
                            whatsapp_review.get("text") or "WhatsApp draft updated.",
                            reply_markup=whatsapp_review.get("reply_markup"),
                        )
                        return
                except Exception as exc:
                    logger.error(
                        "[Telegram] Voice WhatsApp reply review routing failed: %s",
                        exc,
                        exc_info=True,
                    )
                from distr.core.workflow.interactions import handle_telegram_workflow_reply, workflow_reply_message

                workflow_reply = handle_telegram_workflow_reply(
                    combined,
                    chat_id=voice_chat_id,
                    resolver_id=str(getattr(self, "telegram_user_id", "") or ""),
                    source="telegram_voice",
                    background=True,
                )
                if workflow_reply:
                    self._stop_typing_loop()
                    if not workflow_reply.get("idempotent"):
                        self.send_to_telegram(workflow_reply_message(workflow_reply, voice=True))
                    return

            # Explicit work commands become tickets or workflow actions; ordinary
            # conversation continues to the agent below.
            from distr.core.work_intake import WorkIntake, WorkIntakeAttachment, get_work_intake_service

            attachments = [
                WorkIntakeAttachment(kind=file.kind, path=file.path, name=file.name, mime_type=file.mime_type)
                for file in downloaded_files.values()
            ]
            attachments.extend(
                WorkIntakeAttachment(kind="image", path=path, name=Path(path).name)
                for path in dict.fromkeys(image_paths) if path not in downloaded_files
            )
            from distr.core.work_intake.conversation import attach_conversation_context

            intake = WorkIntake(
                source="telegram",
                user_text=combined if input_type != "voice" else "",
                transcript=combined if input_type == "voice" else "",
                source_user_id=str(getattr(self, "telegram_user_id", "") or ""),
                source_thread_id=str(getattr(self, "_telegram_batch_thread_id", "") or ""),
                source_message_id=source_message_id,
                attachments=attachments,
                metadata={
                    "input_type": input_type,
                    "source_message_ids": list(dict.fromkeys(source_message_ids)),
                },
            )
            attach_conversation_context(
                intake,
                chat_id=getattr(self, "_telegram_batch_thread_id", None),
            )
            # Bind the original per-message text before ingest persists its decision.
            telegram_source["intake_uid"] = intake.intake_uid
            intake.metadata["telegram_source"] = telegram_source
            decision = get_work_intake_service().ingest(intake)
            if decision.handled:
                self._stop_typing_loop()
                reply = decision.response_text or "Your request was routed."
                self.send_to_telegram(f"{reply}\n\n{media_warning}" if media_warning else reply)
                return
            # Correlate the normal agent's eventual final answer with the exact
            # durable answer_directly decision. The outbound event layer clears
            # these fields only after the response event is persisted.
            self._pending_work_intake_uid = intake.intake_uid
            self._pending_work_intake_thread_id = intake.source_thread_id
        except Exception:
            logger.exception("[Telegram] Request routing failed; falling back to conversational agent")

        try:
            from distr.core.integrations.bus import get_integration_message_bus

            logger.info(
                "[Telegram] 📤 Flushing batch (%d messages, input_type=%s) to agent: '%s'",
                len(items), input_type, combined[:80],
            )
            context = "\n".join(filter(None, [
                *(f"[Telegram {file.kind} saved to {file.path}]" for file in downloaded_files.values()),
                media_warning,
            ]))
            if combined:
                handoff_text = combined
            elif image_paths:
                handoff_text = (
                    "The user sent an image with no caption. Look at it and tell them what you "
                    "can see, then ask what they want done with it."
                )
            else:
                handoff_text = (
                    "The user sent a file with no caption. Tell them what you received and ask "
                    "what they want done with it."
                )
            accepted = get_integration_message_bus().deliver_telegram_user_input(
                text=f"{handoff_text}\n{context}" if context else handoff_text,
                image_path=image_paths[0] if image_paths else None,
                telegram_chat_id=telegram_thread_id,
                speak=None,
                input_type=input_type,
                telegram_source=telegram_source,
            )
            if accepted is False:
                self._pending_work_intake_uid = None
                self._pending_work_intake_thread_id = None
                self._stop_typing_loop()
                self.send_to_telegram(
                    "I received that, but could not hand it to the agent. Please try again."
                )
                logger.error(
                    "[Telegram] Batch handoff to agent failed (input_type=%s)",
                    input_type,
                )
                return
            logger.info("[Telegram] ✅ Batch flushed to agent (input_type=%s)", input_type)
        except Exception as e:
            logger.error("Failed to flush Telegram batch: %s", e, exc_info=True)
            # Stop typing on error — otherwise the loop runs forever
            self._stop_typing_loop()

    def _enqueue_telegram_batch(
        self,
        text: str,
        image_path: str = None,
        input_type: str = "text",
        source_message_id=None,
        downloaded_file: _DownloadedTelegramFile | None = None,
    ):
        """Add a message to the batch buffer and (re)start the flush timer."""
        uid = getattr(self, "telegram_user_id", None)
        if uid is not None:
            try:
                thread_id = int(uid)
            except (TypeError, ValueError):
                pass
            else:
                if getattr(self, "_telegram_batch_thread_id", None) != thread_id:
                    self._telegram_batch_buffer.clear()
                    self._telegram_file_wait_deadline = None
                    self._telegram_batch_thread_id = thread_id
        if text and downloaded_file is None:
            for file in self._take_pending_telegram_files(self._telegram_batch_thread_id):
                self._enqueue_telegram_file(file)
        try:
            from distr.core.integrations.telegram.reply_mode import telegram_reply_mode_store

            input_type = telegram_reply_mode_store.effective_input_type(
                input_type=input_type,
                chat_id=uid,
            )
        except Exception:
            pass
        action = "record_voice" if input_type == "voice" else "typing"
        self._start_typing_loop(action)  # Keep Telegram status alive while batching
        self._telegram_batch_buffer.append(
            (text, bool(image_path), image_path, input_type, source_message_id, downloaded_file)
        )
        self._telegram_batch_timer.start(self._TELEGRAM_BATCH_DELAY_MS)

    def _take_pending_telegram_files(self, chat_id) -> list[_DownloadedTelegramFile]:
        pending = getattr(self, "_pending_telegram_files", [])
        self._pending_telegram_files = []
        cutoff = time.monotonic() - _TELEGRAM_FILE_CONTEXT_SECONDS
        return sorted(
            (file for file in pending if file.chat_id == str(chat_id) and file.received_at >= cutoff),
            key=lambda file: file.received_at,
        )

    def _enqueue_telegram_file(self, file: _DownloadedTelegramFile):
        self._enqueue_telegram_batch(
            file.caption,
            file.path if (file.kind == "image" and file.path) else None,
            source_message_id=file.source_message_id or None,
            downloaded_file=file,
        )

    @Slot(object)
    def _finish_telegram_file_download(self, result):
        # Download threads return immutable results. The Qt thread owns the batch and pending files.
        file, path = result
        if file not in self._telegram_file_downloads:
            return
        deadline = self._telegram_file_wait_deadline
        if (deadline is not None and time.monotonic() >= deadline
                and str(self._telegram_batch_thread_id) == file.chat_id):
            self._flush_telegram_batch()
            if file not in self._telegram_file_downloads:
                return
        self._telegram_file_downloads.remove(file)
        if file.chat_id != str(getattr(self, "telegram_user_id", None)):
            return
        file = replace(file, path=path)
        pending = self._take_pending_telegram_files(file.chat_id)
        active_batch = (
            str(getattr(self, "_telegram_batch_thread_id", None)) == file.chat_id
            and any(item[0] for item in self._telegram_batch_buffer)
        )
        if not file.caption and not active_batch:
            # No caption yet: hold the file briefly in case a description follows,
            # but arm the batch timer so a caption-less attachment still reaches the
            # agent (with a placeholder) instead of being parked indefinitely.
            self._pending_telegram_files = pending + [file]
            try:
                self._telegram_batch_thread_id = int(file.chat_id)
            except (TypeError, ValueError):
                self._telegram_batch_thread_id = file.chat_id
            self._telegram_batch_timer.start(self._TELEGRAM_BATCH_DELAY_MS)
            return
        for item in pending:
            self._enqueue_telegram_file(item)
        self._enqueue_telegram_file(file)
        if self._telegram_file_wait_deadline is not None:
            self._flush_telegram_batch()

    def _handle_voice_message(self, url, media_type, message_id=None):
        """Trigger background thread used for transcription (requests/STT)."""
        if not url:
            logger.warning("[Telegram] ⚠️ No download_url for %s — skipping transcription", media_type)
            self.send_to_telegram("I couldn't open that voice note. Please resend it or send it as text.")
            return
        # Show "recording" indicator so user knows we're processing a voice note, not typing text
        self._start_typing_loop("record_voice")
        threading.Thread(
            target=self._transcribe_voice_task,
            args=(url, media_type, message_id),
            daemon=True,
        ).start()

    @staticmethod
    def _wait_for_stt_ready_app(*, timeout_s: float = 20.0, poll_s: float = 0.25):
        """Wait for QApplication.agent_command_queue (and STT readiness) during startup."""
        from PySide6.QtWidgets import QApplication

        deadline = time.monotonic() + max(0.0, float(timeout_s))
        while True:
            app = QApplication.instance()
            queue_ready = bool(app and getattr(app, "agent_command_queue", None) is not None)
            stt_flag = getattr(app, "stt_ready", None) if app is not None else None
            if queue_ready and (stt_flag is None or bool(stt_flag)):
                return app
            if time.monotonic() >= deadline:
                return app
            time.sleep(max(0.05, float(poll_s)))

    def _transcribe_voice_task(self, media_url, media_type, source_message_id=None):
        """Background task to download, convert, and transcribe voice notes."""
        if not requests:
            logger.error("[Telegram] ❌ requests library not available — cannot download voice note")
            self._stop_typing_loop()
            self.send_to_telegram("I can't process voice notes right now. Please send it as text.")
            return

        try:
            # Typing loop already started by _handle_voice_message (as record_voice)

            # Download
            logger.info("[Telegram] Downloading %s for transcription", media_type)
            resp = requests.get(media_url, timeout=30)
            if resp.status_code != 200:
                logger.error("[Telegram] ❌ Failed to download voice: HTTP %s", resp.status_code)
                self._stop_typing_loop()
                self.send_to_telegram("I couldn't download that voice note. Please resend it or send it as text.")
                return

            temp_dir = Path(tempfile.gettempdir()) / "decisions_ai_telegram"
            temp_dir.mkdir(parents=True, exist_ok=True)
            ext = ".ogg" if media_type == "voice" else ".mp3"
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            fpath = temp_dir / f"telegram_{timestamp}{ext}"

            with open(fpath, "wb") as f:
                f.write(resp.content)

            logger.info(
                "[Telegram] 🎙️ Downloaded voice note (%s bytes, %s). Converting & transcribing...",
                len(resp.content), ext,
            )

            # Convert OGG Opus → WAV for STT compatibility (ffmpeg is sub-second)
            wav_path = fpath.with_suffix(".wav")
            try:
                import subprocess
                result = subprocess.run(
                    ["ffmpeg", "-y", "-i", str(fpath), "-ar", "16000", "-ac", "1", str(wav_path)],
                    capture_output=True, timeout=10
                )
                if result.returncode == 0 and wav_path.exists():
                    logger.info("[Telegram] Converted to WAV: %s", wav_path)
                    fpath = wav_path
                else:
                    logger.warning("[Telegram] ffmpeg conversion failed (rc=%d), using original file", result.returncode)
            except FileNotFoundError:
                logger.warning("[Telegram] ffmpeg not found, using original OGG file")
            except Exception as e:
                logger.warning("[Telegram] ffmpeg conversion error: %s, using original file", e)

            # Send typing indicator again before transcription
            # (loop is already running, no need for one-shot)

            # Wait briefly during startup for the agent command queue & STT to finish initializing.
            app = self._wait_for_stt_ready_app(timeout_s=20.0, poll_s=0.25)

            if app and hasattr(app, "agent_command_queue") and app.agent_command_queue is not None:
                import uuid
                req_id = str(uuid.uuid4())
                logger.info("[Telegram] 🎙️ Submitting voice note for transcription (request_id: %s, file: %s)", req_id, fpath)
                app.agent_command_queue.put(
                    (
                        "transcribe_file",
                        {
                            "audio_file_path": str(fpath),
                            "request_id": req_id,
                            "input_type": "voice",
                            "source_message_id": str(source_message_id or ""),
                        },
                    ),
                    block=False,
                )
            else:
                logger.warning("[Telegram] ⚠️ Agent queue not available for transcription — voice note will not be processed")
                self._stop_typing_loop()
                self.send_to_telegram("I'm still getting ready to transcribe voice notes. Please try again in a moment or send it as text.")

        except requests.exceptions.Timeout:
            logger.error("[Telegram] ❌ Voice download timed out after 30s — URL may have expired")
            self._stop_typing_loop()
            self.send_to_telegram("That voice note took too long to download. Please resend it or send it as text.")
        except (requests.exceptions.ConnectionError, ConnectionResetError) as exc:
            logger.warning("[Telegram] Voice download connection dropped (%s)", type(exc).__name__)
            self._stop_typing_loop()
            self.send_to_telegram("I lost the connection while downloading your voice note. Please resend it or send it as text.")
        except Exception as e:
            logger.error("[Telegram] ❌ Voice transcription error: %s", type(e).__name__)
            self._stop_typing_loop()
            self.send_to_telegram("I couldn't process that voice note. Please resend it or send it as text.")

    # -------------------------------------------------------------------------
    #  Incoming file handling (photos, documents, video from Telegram)
    # -------------------------------------------------------------------------

    def _handle_file_message(
        self, media: dict, caption: Optional[str] = None, message_id=None
    ):
        """Download a photo/document/video from Telegram and save to Downloads.

        After saving, the file path and any caption are forwarded to the agent
        so it can decide what to do (analyse the image, extract text from a PDF,
        create a ticket, etc.).
        """
        media_type = media.get("type") or "document"
        mime_type = str(media.get("mime_type") or "")
        file_name = str(media.get("file_name") or "")
        is_image_doc = (
            media_type == "photo"
            or mime_type.lower().startswith("image/")
            or Path(file_name).suffix.lower() in {".png", ".jpg", ".jpeg", ".jfif", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".heic"}
        )
        file = _DownloadedTelegramFile(
            chat_id=str(self.telegram_user_id), source_message_id=str(message_id or ""),
            path="", kind="image" if is_image_doc else media_type,
            name=str(file_name or f"Telegram {media_type}"),
            mime_type=mime_type, caption=str(caption or "").strip(),
            received_at=time.monotonic(),
        )
        self._telegram_file_downloads.add(file)
        worker = threading.Thread(
            target=self._download_and_forward_file,
            args=(media, file),
            daemon=True,
        )
        try:
            worker.start()
        except RuntimeError:
            self._finish_telegram_file_download((file, ""))

    def _download_and_forward_file(self, media: dict, file: _DownloadedTelegramFile):
        """Background thread: download file → save → forward to agent."""
        from PySide6.QtCore import QMetaObject, Qt, Q_ARG

        path = ""
        media_type = media.get("type") or "document"
        download_url = media.get("download_url")
        file_name = media.get("file_name")  # documents have this

        try:
            if not requests or not download_url:
                logger.warning("[Telegram] Download unavailable for %s", media_type)
                return
            logger.info("[Telegram] 📥 Downloading %s from Telegram...", media_type)
            resp = requests.get(download_url, timeout=60)
            if resp.status_code != 200:
                logger.error("[Telegram] Download failed: HTTP %s", resp.status_code)
                return

            # Determine save directory
            save_dir = Path.home() / "Downloads" / "DecisionsAI"
            save_dir.mkdir(parents=True, exist_ok=True)

            # Reserve a distinct path even when two downloads have the same filename.
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            if file_name:
                safe_name = "".join(c if c.isalnum() or c in "._- " else "_" for c in file_name)
                prefix = f"{timestamp}_"
                suffix = f"_{safe_name}"
            else:
                # Infer extension from mime or media type
                ext_map = {
                    "photo": ".jpg",
                    "video": ".mp4",
                    "document": ".bin",
                }
                ext = ext_map.get(media_type, ".bin")
                if file.mime_type:
                    import mimetypes as _mt
                    guessed = _mt.guess_extension(file.mime_type)
                    if guessed:
                        ext = guessed
                prefix = f"telegram_{media_type}_{timestamp}_"
                suffix = ext

            dest = None
            try:
                with tempfile.NamedTemporaryFile(dir=save_dir, prefix=prefix, suffix=suffix, delete=False) as output:
                    dest = Path(output.name)
                    output.write(resp.content)
            except OSError:
                if dest is not None:
                    dest.unlink(missing_ok=True)
                raise

            file_size = len(resp.content)
            logger.info(
                "[Telegram] ✅ Saved %s (%s bytes) → %s",
                media_type, file_size, dest,
            )

            path = str(dest)
        except Exception as e:
            logger.error("[Telegram] File download error: %s", type(e).__name__)
        finally:
            sig = getattr(self, "_telegram_file_download_done", None)
            if sig is not None and hasattr(sig, "emit"):
                sig.emit((file, path))
            else:
                self._finish_telegram_file_download((file, path))

    # =========================================================================
    # Sending Logic
    # =========================================================================

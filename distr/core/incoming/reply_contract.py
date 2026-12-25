"""Closed-Loop Source-Native Reply Contract (Stage W5).

Binds every incoming request (Gmail, WhatsApp, Telegram, Jira) to an immutable
ReplyContract from INTAKE. Reply drafts are physically gated on:
  1. Work-item ledger state == DRAFT_READY
  2. Verified Proof Bundle (proof_verified=True)
and always route back to the exact originating channel with one Telegram approval card.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

CHANNEL_TO_DRAFT_TYPE = {
    "gmail": "gmail_draft",
    "email": "gmail_draft",
    "whatsapp": "whatsapp_draft",
    "telegram": "telegram_reply",
    "jira": "jira_comment_draft",
}


@dataclass(frozen=True)
class ReplyContract:
    work_item_id: str
    source_channel: str
    recipient: str
    thread_ref: str = ""
    subject: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_verified_reply_draft(
    contract: ReplyContract,
    *,
    ledger_state: str,
    proof_verified: bool,
    body_text: str,
) -> dict[str, Any]:
    """Create a source-native reply draft ONLY after verified work reaches DRAFT_READY."""
    state_norm = str(ledger_state or "").strip().upper()
    if state_norm != "DRAFT_READY" or not proof_verified:
        return {
            "created": False,
            "reason": "work_not_verified_for_draft",
            "draft": None,
            "telegram_approval_card": None,
        }

    ch = str(contract.source_channel or "").strip().lower()
    draft_type = CHANNEL_TO_DRAFT_TYPE.get(ch)
    if not draft_type:
        return {
            "created": False,
            "reason": f"unsupported_source_channel:{ch}",
            "draft": None,
            "telegram_approval_card": None,
        }

    clean_body = str(body_text or "").strip()
    if not clean_body:
        return {
            "created": False,
            "reason": "empty_reply_body",
            "draft": None,
            "telegram_approval_card": None,
        }

    draft = {
        "draft_type": draft_type,
        "source_channel": ch,
        "work_item_id": contract.work_item_id,
        "recipient": contract.recipient,
        "thread_ref": contract.thread_ref,
        "subject": contract.subject,
        "body": clean_body,
        "status": "draft_ready_for_approval",
    }
    channel_label = "Gmail" if draft_type == "gmail_draft" else (
        "WhatsApp" if draft_type == "whatsapp_draft" else ch.capitalize()
    )
    approval_card = (
        f"Work verified for {contract.work_item_id}. "
        f"A {channel_label} reply draft to {contract.recipient} is ready. "
        f"Reply 'send {contract.work_item_id}' to deliver it, or 'edit {contract.work_item_id}' to adjust it."
    )
    return {
        "created": True,
        "reason": "draft_ready",
        "draft": draft,
        "telegram_approval_card": approval_card,
    }

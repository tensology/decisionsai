"""Structured outbound communication events for DecisionsAI."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

VALID_AUDIENCES = frozenset({"owner", "client"})
VALID_CHANNELS = frozenset({"telegram", "desktop", "voice", "dev_thread", "whatsapp", "gmail", "jira"})
VALID_URGENCIES = frozenset({"interrupt", "coalesce", "digest"})
VALID_KINDS = frozenset({"success", "failure", "input", "approval", "info"})


@dataclass
class CommsEvent:
    """Canonical payload for any outbound owner-facing or client-facing message."""

    audience: str = "owner"  # "owner" | "client"
    channel: str = "telegram"  # "telegram" | "desktop" | "voice" | "dev_thread" | "whatsapp" | "gmail" | "jira"
    urgency: str = "coalesce"  # "interrupt" | "coalesce" | "digest"
    kind: str = "info"  # "success" | "failure" | "input" | "approval" | "info"
    project: str = ""
    job_name: str = ""
    outcome: str = ""
    blocker: str = ""
    next_action: str = ""
    contact: str = ""
    buttons: list[dict[str, str]] = field(default_factory=list)
    dedupe_key: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

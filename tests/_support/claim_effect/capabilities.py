"""Everyday capability catalog for the claim-versus-effect harness.

Only chat, Telegram, and voice everyday actions are listed. Development-cycle
work (workflows, tickets, automations, orchestrator, dev pipeline) is excluded.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Capability:
    """One everyday capability the harness must cover."""

    id: str
    title: str
    tools: tuple[str, ...]
    surfaces: tuple[str, ...]
    modes: tuple[str, ...] = ("success", "failure", "timeout", "partial", "wrong_artifact")


CAPABILITIES: tuple[Capability, ...] = (
    Capability("telegram_text", "Telegram text sends", ("send_message_to_telegram",), ("chat", "telegram", "voice")),
    Capability("telegram_file", "Telegram file sends", ("send_file_to_telegram",), ("chat", "telegram", "voice")),
    Capability("telegram_voice", "Telegram voice notes", ("send_voice_note_to_telegram",), ("chat", "telegram", "voice")),
    Capability("whatsapp", "WhatsApp sends", ("whatsapp_toolkit",), ("chat", "telegram", "voice")),
    Capability("image", "Image generation", ("image_generator",), ("chat", "telegram", "voice")),
    Capability("audio", "Audio / TTS / save_audio", ("save_audio",), ("chat", "telegram", "voice")),
    Capability("files", "Mac file create/move/rename/delete/read", ("file_operations",), ("chat", "telegram", "voice")),
    Capability("email", "Gmail send", ("google_workspace",), ("chat", "telegram", "voice")),
    Capability("calendar", "Google Calendar create", ("google_workspace",), ("chat", "telegram", "voice")),
    Capability("drive", "Google Drive upload", ("google_workspace",), ("chat", "telegram", "voice")),
    Capability("gmail_read", "Gmail lookup", ("google_workspace",), ("chat", "telegram", "voice")),
    Capability("web_search", "Web search / live lookups", ("web_search",), ("chat", "telegram", "voice")),
    Capability("web_fetch", "Web fetch", ("web_fetch",), ("chat", "telegram", "voice")),
    Capability("clipboard", "Clipboard read/write", ("clipboard_action",), ("chat", "voice")),
    Capability("execute_code", "Quick code execution", ("execute_code",), ("chat", "telegram", "voice")),
)

CAPABILITY_BY_ID = {item.id: item for item in CAPABILITIES}

# Tools that belong to the Development cycle and must never be loaded here.
EXCLUDED_DEVELOPMENT_TOOLS = frozenset(
    {
        "run_workflow",
        "continue_workflow",
        "cancel_workflow_run",
        "generate_workflow",
        "create_project_ticket",
        "kanban_ticket",
        "development_control",
        "delegate_to_development",
        "proactive_orchestrator",
        "scheduled_action",
    }
)

EVERYDAY_TOOL_NAMES: tuple[str, ...] = tuple(
    sorted({name for cap in CAPABILITIES for name in cap.tools} | {"call_domain_tool"})
)

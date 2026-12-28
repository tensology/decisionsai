"""Unified outbound communication gateway and zero-leak voice guard."""

from distr.core.comms.events import CommsEvent
from distr.core.comms.gateway import CommsGateway, get_comms_gateway
from distr.core.comms.thread_summary import build_thread_executive_summary
from distr.core.comms.voice_guard import (
    bound_complete_sentences,
    find_robotic_leaks,
    format_client_message,
    format_owner_message,
    sanitize_owner_text,
)
from distr.core.comms.voice_writer import (
    group_completed_digest_items,
    polish_digest_message,
)

__all__ = [
    "CommsEvent",
    "CommsGateway",
    "get_comms_gateway",
    "sanitize_owner_text",
    "format_owner_message",
    "format_client_message",
    "find_robotic_leaks",
    "bound_complete_sentences",
    "group_completed_digest_items",
    "polish_digest_message",
    "build_thread_executive_summary",
]

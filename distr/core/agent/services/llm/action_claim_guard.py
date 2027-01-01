"""Deterministic guard against zero-tool-call action hallucinations and empty turns.

When a user asks the agent to perform a real side effect or inspect live
external state (Gmail, Spotify, volume, Wi-Fi, files, browser, tickets, etc.)
and the model returns text claiming it already did or checked it *without
calling any tool*, this guard intercepts the reply so the provider can either
force a bounded corrective tool retry or replace the lie with an honest notice.
"""

from __future__ import annotations

import re
from typing import Iterable

EMPTY_RESPONSE_FALLBACK = (
    "I didn't get a response back from the model just now. Could you try sending that again?"
)

UNVERIFIED_ACTION_FALLBACK = (
    "I didn't actually run a tool for that, so nothing was changed or checked yet. "
    "Try sending that again and I'll execute it directly."
)

ACTION_CLAIM_CORRECTION_PROMPT = (
    "System check: Your previous reply claimed to perform or check an action, but you did not call any tool. "
    "No action has been taken and no external data has been read. "
    "Call the appropriate tool now to fulfill the user's request, or reply honestly explaining what you cannot do."
)

LIVE_LOOKUP_CORRECTION_PROMPT = (
    "System check: The user asked for live or current information such as opening hours, "
    "whether a place is open, prices, weather, events, or news. You did not call a lookup tool. "
    "Call web_search now. If web_search is not in the tools list, call call_domain_tool with "
    "tool_name web_search. Do not say you cannot check live information, and do not guess from "
    "general knowledge, unless a lookup already failed or no lookup tool is configured. "
    "If a lookup fails, say exactly what failed."
)

LIVE_LOOKUP_FALLBACK = (
    "I didn't actually look that up, so I don't have a live answer yet. "
    "Please ask again and I'll check current information first."
)

_LOOKUP_TOOL_NAMES = frozenset({"web_search", "web_fetch"})

_PREMATURE_LIVE_REFUSAL_RE = re.compile(
    r"(?i)\b(?:"
    r"i\s+(?:can'?t|cannot|couldn'?t|could\s+not|am\s+unable\s+to)\s+"
    r"(?:check|look(?:\s+that|\s+this|\s+it)?\s+up|verify|confirm|see|tell)"
    r"|can'?t\s+check\s+live"
    r"|cannot\s+check\s+live"
    r"|from\s+here"
    r"|grain\s+of\s+salt"
    r"|don'?t\s+have\s+(?:live|current|real[- ]time)"
    r"|do\s+not\s+have\s+(?:live|current|real[- ]time)"
    r"|unable\s+to\s+(?:check|look\s+up|verify)\s+(?:live|current|opening|hours)"
    r")"
)

_HEDGED_LIVE_GUESS_RE = re.compile(
    r"(?i)\b(?:"
    r"typically|usually|generally|as\s+far\s+as\s+i\s+know|"
    r"i\s+(?:think|believe|suspect)|should\s+be\s+open|might\s+be\s+(?:open|closed)|"
    r"probably\s+(?:open|closed)"
    r")"
)

_ACTIONABLE_REQUEST_RE = re.compile(
    r"(?i)\b(?:"
    # Mail / messaging / calendar
    r"(?:check|read|search|find|list|show|send|reply|draft|email|mail)\b.{0,40}\b(?:gmail|email|emails|inbox|mail|whatsapp|telegram|message|messages|calendar|events|meeting)"
    r"|(?:gmail|inbox|whatsapp|telegram)\b"
    # Media & volume
    r"|(?:play|pause|stop|resume|skip|next|previous)\s+(?:the\s+)?(?:music|song|track|spotify|apple\s+music|audio|playback)"
    r"|\b(?:play|pause|stop|open)\s+spotify\b"
    r"|\b(?:set|turn|raise|lower|increase|decrease|change|adjust|check|get|mute|unmute)\b.{0,30}\b(?:volume|sound|audio|speaker|speakers|brightness)\b"
    r"|\b(?:mute|unmute)\b"
    # Machine controls
    r"|\b(?:turn|switch|toggle|enable|disable|set)\b.{0,25}\b(?:wi-?fi|bluetooth|dark\s+mode|light\s+mode|do\s+not\s+disturb|sleep|screen)\b"
    r"|\b(?:lock\s+(?:my\s+|the\s+)?(?:screen|mac|computer)|put\s+(?:my\s+|the\s+)?(?:mac|computer)\s+to\s+sleep|battery\s+(?:level|status|percentage))\b"
    # Apps / browser / files / clipboard / tickets
    r"|\b(?:open|launch|close|quit|restart|focus)\s+(?:the\s+)?(?:app|chrome|brave|safari|firefox|cursor|terminal|finder|slack|spotify|notes|calendar|decisions|browser|url|website|page|file)\b"
    r"|\b(?:take\s+a\s+screenshot|read\s+(?:my\s+|the\s+)?clipboard|paste\s+|copy\s+|create\s+(?:a\s+)?ticket|move\s+(?:the\s+)?ticket|delete\s+(?:the\s+)?file|run\s+(?:the\s+)?command|search\s+the\s+web)\b"
    r"|\b(?:put|write|set|save|copy|draft|build|generate)\b.{0,50}\bclipboard\b"
    r")"
)

_HONEST_NON_COMPLETION_RE = re.compile(
    r"(?i)\b(?:"
    r"i\s+(?:can'?t|cannot|couldn'?t|could\s+not|am\s+unable\s+to|don'?t\s+have|do\s+not\s+have|didn'?t|did\s+not|haven'?t|have\s+not|wasn'?t\s+able)"
    r"|unable\s+to\b"
    r"|would\s+you\s+like\s+me\s+to\b"
    r"|do\s+you\s+want\s+me\s+to\b"
    r"|should\s+i\b"
    r"|please\s+(?:confirm|clarify|specify|provide|share)"
    r"|which\s+(?:one|account|app|file|email|project|playlist|song)"
    r"|not\s+(?:connected|available|configured|signed\s+in|found)"
    r"|no\s+tool\b"
    r")"
)

_COMPLETION_CLAIM_RE = re.compile(
    r"(?i)(?:"
    r"^\s*(?:done|all\s+done|completed|handled|taken\s+care\s+of|playing|paused|resumed|stopped|muted|unmuted|sent|opened|closed|locked)[.!?\s]*$"
    r"|\b(?:i(?:'ve|\s+have)?\s+(?:just\s+)?(?:sent|emailed|checked|searched|looked\s+(?:at|in|through)|found|read|set|turned|raised|lowered|adjusted|changed|muted|unmuted|played|started\s+playing|paused|resumed|stopped|skipped|opened|launched|closed|quit|restarted|locked|enabled|disabled|toggled|created|updated|deleted|moved|scheduled|saved|copied|pasted|ran|executed|taken\s+a\s+screenshot))\b"
    r"|\b(?:email|message|reply|draft)\s+(?:has\s+been\s+)?sent\b"
    r"|\b(?:volume|brightness)\s+(?:is\s+now|has\s+been\s+set|set\s+to)\b"
    r"|\b(?:now\s+playing|playing\s+(?:spotify|apple\s+music|music|the\s+music|your\s+music|that\s+(?:song|track))|spotify\s+is\s+(?:now\s+)?playing|music\s+(?:is\s+)?(?:now\s+)?(?:playing|paused|stopped))\b"
    r"|\b(?:wi-?fi|bluetooth|dark\s+mode|light\s+mode)\s+(?:is\s+now|has\s+been)\s+(?:on|off|enabled|disabled|toggled)\b"
    r"|\b(?:in|to|into|onto)\s+your\s+clipboard\b"
    r"|\b(?:you\s+have\s+(?:no|\d+)\s+(?:new\s+|unread\s+)?(?:emails|messages)|your\s+(?:gmail|inbox|battery)\s+(?:is|shows|has))\b"
    r")"
)


def is_actionable_user_request(user_message: str) -> bool:
    """Return True when the user asked for a real tool/side-effect or live data check."""
    try:
        from distr.core.agent.services.llm.tool_execution_policy import (
            _latest_user_instruction,
        )

        text = _latest_user_instruction(user_message)
    except Exception:
        text = str(user_message or "").strip()
    if not text or len(text) < 3:
        return False
    # Ignore pure explanatory / conceptual questions ("how do I mute Spotify?", "what is volume?")
    if re.match(r"(?i)^\s*(?:how\s+do\s+i|how\s+does|what\s+is|what\s+are|why\s+does|explain|tell\s+me\s+about)\b", text):
        return False
    return bool(_ACTIONABLE_REQUEST_RE.search(text))


def detect_unverified_action_claim(
    user_message: str,
    assistant_reply: str,
    *,
    available_tools: Iterable[object] | None = None,
) -> str:
    """Return a non-empty reason if the assistant claimed an action with 0 tool calls."""
    if available_tools is not None and not list(available_tools):
        return ""
    reply = str(assistant_reply or "").strip()
    if not reply:
        return ""
    if not is_actionable_user_request(user_message):
        return ""
    if _HONEST_NON_COMPLETION_RE.search(reply):
        return ""
    if _COMPLETION_CLAIM_RE.search(reply):
        return "unverified_action_claim"
    return ""


def _tool_names(available_tools: Iterable[object] | None) -> set[str]:
    names: set[str] = set()
    for item in available_tools or ():
        if isinstance(item, dict):
            function = item.get("function") if isinstance(item.get("function"), dict) else item
            name = str((function or {}).get("name") or item.get("name") or "").strip()
        else:
            name = str(getattr(item, "name", "") or "").strip()
        if name:
            names.add(name)
    return names


def lookup_tool_available(available_tools: Iterable[object] | None) -> bool:
    """Return True when a web lookup tool is offered for this turn."""
    if available_tools is None:
        return True
    names = _tool_names(available_tools)
    if not names:
        return False
    return bool(names & _LOOKUP_TOOL_NAMES)


def detect_premature_live_lookup_refusal(
    user_message: str,
    assistant_reply: str,
    *,
    available_tools: Iterable[object] | None = None,
) -> str:
    """Return a reason when a live question was answered without attempting lookup."""
    from distr.core.agent.tool_intents import is_live_lookup_request

    try:
        from distr.core.agent.services.llm.tool_execution_policy import (
            _latest_user_instruction,
        )

        text = _latest_user_instruction(user_message)
    except Exception:
        text = str(user_message or "").strip()
    if not is_live_lookup_request(text):
        return ""
    if not lookup_tool_available(available_tools):
        return ""
    reply = str(assistant_reply or "").strip()
    if not reply:
        return ""
    # A short clarifying question is not a live-info refusal.
    if reply.endswith("?") and len(reply) <= 180 and not _PREMATURE_LIVE_REFUSAL_RE.search(reply):
        return ""
    if _PREMATURE_LIVE_REFUSAL_RE.search(reply) or _HEDGED_LIVE_GUESS_RE.search(reply):
        return "premature_live_lookup_refusal"
    # Live questions should not be answered from general knowledge with zero tools.
    return "premature_live_lookup_refusal"

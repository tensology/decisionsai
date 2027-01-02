"""Relevance rules for which tools a chat turn gets to see.

Replaces the ad-hoc keyword blocks that used to live in
``core_mixin._get_filtered_tools`` with named intent groups, and gives the
embedding retriever a relevance threshold instead of a blind top-K:

* ``select_by_relevance`` keeps the top-K tools that clear a floor score and
  adds any extra tool that scores strongly, so a clearly relevant tool is never
  cut just because it ranked 16th, and near-zero matches stop padding the list.
* ``intent_tool_names`` maps a request to intent groups (Development state,
  planning, mail, calendar, delegated device work). Each group pins the tools
  that answer it.
* ``describe_tool`` gives MCP tools (Laya, Headroom, Composio, …) and built
  artifact tools a real description for retrieval instead of their class name.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

# --- relevance threshold ----------------------------------------------------

# Cosine floors below which a tool is noise for this request, and the score at
# which a tool is relevant enough to include even beyond K.
RELEVANCE_FLOOR = {"sbert": 0.12, "tfidf": 0.01}
STRONG_MATCH = {"sbert": 0.45, "tfidf": 0.30}
MAX_EXTRA_STRONG = 6
MIN_KEEP = 3


def select_by_relevance(names: Sequence[str], scores: Sequence[float], k: int, backend: str) -> list[str]:
    """Return tool names ranked by score, cut by threshold rather than count alone."""
    if not names:
        return []
    floor = RELEVANCE_FLOOR.get(backend, 0.0)
    strong = STRONG_MATCH.get(backend, 1.01)
    ranked = sorted(range(len(names)), key=lambda i: float(scores[i]), reverse=True)
    selected: list[str] = []
    for position, index in enumerate(ranked):
        score = float(scores[index])
        if position < k:
            if score >= floor or position < MIN_KEEP and score > 0:
                selected.append(names[index])
        elif score >= strong and len(selected) < k + MAX_EXTRA_STRONG:
            selected.append(names[index])
        else:
            break
    return selected


# --- intent groups ----------------------------------------------------------

@dataclass(frozen=True)
class IntentGroup:
    name: str
    tools: tuple[str, ...]
    patterns: tuple[str, ...] = ()

    def matches(self, text: str) -> bool:
        return any(re.search(pattern, text, re.IGNORECASE) for pattern in self.patterns)


DEVELOPMENT_TOOLS = ("development_control", "create_ticket", "kanban_ticket", "terminal_overview", "planning")

WORK_STATUS_TOOLS = (
    "get_project_status",
    "development_control",
    "development_overview",
    "terminal_overview",
    "get_active_workflow_runs",
    "work_ops",
)

WORK_STATUS_GROUP = IntentGroup(
    name="work_status",
    tools=WORK_STATUS_TOOLS,
    patterns=(
        r"\bwhat(?:'s|s|\s+is|\s+are)\s+(?:currently\s+)?(?:in\s+flight|in\s+progress|on\s+the\s+go|running|going\s+on|happening)\b",
        r"\bwhat(?:'s|s|\s+is)\s+(?:the\s+)?(?:status|progress)\b",
        r"\b(?:any|which)\s+(?:work|jobs?|runs?|projects?)\s+(?:running|in\s+progress|queued|failing|failed)\b",
        r"\b(?:running|queued|failed)\s+(?:work|jobs?|runs?)\b",
    ),
)

_FLIGHT_PLAN_INTENT_RE = re.compile(
    r"\b(?:base[\s_]*jump(?:[\s_]*flight)?|basejump|flight\s*plans?|base_jump_flight)\b",
    re.IGNORECASE,
)

DEVELOPMENT_GROUP = IntentGroup(
    name="development",
    tools=DEVELOPMENT_TOOLS,
    patterns=(
        r"\bdevelopment\b",
        r"\b(?:dev|development)\s+(?:area|tab|page|side|threads?|work)\b",
        r"\b(?:kanban|jira|trello|ticket|tickets|backlog|sprint|lane|lanes)\b",
        r"\b(?:workflow|automation|agent)\s+runs?\b",
        r"\bruns?\s+(?:status|failed|running|stuck)\b",
        r"\b(?:terminal|terminals)\b",
        r"\b(?:codex|cursor|claude\s+code)\s+(?:thread|threads|run|session|is\s+doing)\b",
        r"\bwhat(?:'s|s|\s+is)\s+(?:going\s+on|happening|running|in\s+flight|in\s+progress|on\s+the\s+go)\b",
        r"\bwhat\b[^?.!]{0,40}\b(?:working|busy)\s+on\b",
        r"\b(?:current|active|this)\s+(?:project|thread)\b",
        r"\bwhich\s+(?:project|thread)\b",
        r"\b(?:status|progress)\s+(?:of|on)\s+(?:the\s+)?(?:project|ticket|thread|build|plan)\b",
        r"\b(?:plan|planning|roadmap|milestones?)\b",
        r"\bproposals?\b",
        r"\bincoming\b",
        r"\bharvest\b",
        r"\b(?:dismiss|undismiss|restore|accept|approve|queue)\b.{0,40}\b(?:proposal|proposals|incoming|it|that|this|one)\b",
    ),
)

CONVERSATION_GROUP = IntentGroup(
    name="conversation",
    tools=("read_conversation", "open_thread"),
    patterns=(
        r"\bwhat\s+(?:did\s+)?(?:i|we|he|she|they)\s+(?:say|said|tell|told|write|wrote|ask|asked)\s+(?:to|with)\b",
        r"\bread\s+(?:the|that|this|my)\s+(?:conversation|thread|chat)\b",
        r"\b(?:conversation|chat)\s+with\s+[A-Z]",
        r"\bread_conversation\b",
    ),
)

MEDIA_GROUP = IntentGroup(
    name="media",
    tools=("media_control",),
    patterns=(
        r"\bspotify\b",
        r"\bapple\s+music\b",
        r"\b(?:play|pause|stop|resume|unpause|skip|next|previous|last)\s+(?:the\s+|my\s+|some\s+|this\s+)?(?:music|song|track|audio|playback)\b",
        r"\b(?:what(?:'s|\s+is)\s+(?:currently\s+)?playing|what\s+(?:song|track)\s+is\s+(?:this|playing))\b",
        r"\bvolume\b",
        r"\b(?:louder|quieter|softer|unmute|mute)\b",
    ),
)

MACHINE_GROUP = IntentGroup(
    name="machine",
    tools=("machine_control", "window_management", "wake_up"),
    patterns=(
        r"\b(?:brightness|dim\s+the\s+screen|brighten\s+the\s+screen)\b",
        r"\b(?:dark\s+mode|light\s+mode)\b",
        r"\b(?:battery|disk\s+space|free\s+space|storage\s+left|cpu\s+usage|memory\s+usage|ram\s+usage)\b",
        r"\b(?:wi-?fi|bluetooth|lock\s+(?:my\s+|the\s+)?(?:screen|mac|computer)|sleep\s+(?:the\s+|my\s+)?(?:display|screen)|system\s+settings)\b",
        r"\b(?:running\s+apps|what\s+apps\s+are\s+(?:running|open)|active\s+app|quit\s+[a-z0-9]+)\b",
        r"\b(?:minimi[sz]e|maximi[sz]e|fullscreen|full\s+screen|move\s+(?:this\s+|the\s+)?window|switch\s+(?:desktop|space))\b",
    ),
)

SCREEN_ACTUATOR_GROUP = IntentGroup(
    name="screen_actuator",
    tools=("base_jump_act",),
    patterns=(
        r"\bbase_jump_act\b",
        r"\bbase\s*jump\b",
        r"\b(?:draw|annotate|circle|highlight|point\s+(?:to|at|out)|show\s+me\s+where)\b[^.!?]{0,80}\b(?:on\s+(?:the\s+|my\s+)?screen|arrow|box|card|button|tab|folder|window|finder|brave|this|that|it)\b",
        r"\b(?:open|switch(?:\s+to)?|activate|go\s+to|bring\s+up|select|focus|click)\b[^.!?]{0,90}\b(?:tab|tabs|window)\b",
        r"\b(?:open|switch(?:\s+to)?|activate|click|select|focus|scroll|inspect|verify|check|explain)\b[^.!?]{0,90}\b(?:on\s+(?:the\s+|my\s+)?screen|in\s+(?:finder|brave|chrome|safari|edge|chromium)|browser\s+tab)\b",
    ),
)

TENSOLOGY_MAIL_KEYWORDS = ("tensology mail", "tensology inbox", "mailshot", "mail shot")
_TENSOLOGY_MAIL_PATTERN = r"tensology\s+(?:mail|inbox)|mail\s*shot"
_GOOGLE_MAIL_PATTERN = r"gmail|google\s+mail|google\s+workspace"
_MAIL_NEGATION_PREFIX = r"\b(?:not|rather\s+than|instead\s+of|don['’]?t\s+(?:mean|use|check)|no)\b[^.!?\n,;]{0,40}\s+"
MAIL_DELETE_VERBS = (
    r"\b(?:delete|remove|trash|bin)\s+(?!tool\b|button\b|option\b)"
    r"|\bmove\b[^.!?]{0,120}\bto\s+(?:the\s+)?(?:bin|trash)\b"
)
GMAIL_KEYWORDS = ("gmail", "email", "inbox", "google workspace")
CALENDAR_KEYWORDS = (
    "google calendar", "gcal", "calendar event", "calendar events", "event creation",
    "create calendar", "bulk event", "recurring event",
)
DELEGATED_SOURCE_KEYWORDS = ("telegram", "remote", "desktop", "browser", "phone")
DELEGATED_WORK_KEYWORDS = (
    "pdf", "document", "attachment", "file", "scope", "plan", "prep", "prepare", "http://",
    "https://", "website", "web page", "playwright", "browseruse", "browser use", "screenshot", "click",
)
DELEGATED_HANDOFF_KEYWORDS = ("codex", "cursor", "handoff", "implement", "report back")


def _has(text: str, words: Iterable[str]) -> bool:
    return any(word in text for word in words)


def _positively_mentioned(text: str, pattern: str) -> bool:
    """True when ``pattern`` appears and its latest mention is not negated ('not ... mailshot')."""
    matches = list(re.finditer(rf"\b(?:{pattern})\b", text, re.IGNORECASE))
    if not matches:
        return False
    for match in reversed(matches):
        before = text[max(0, match.start() - 55):match.start()]
        if not re.search(rf"{_MAIL_NEGATION_PREFIX}$", before, re.IGNORECASE):
            return True
    return False


def explicit_mail_providers(text: str) -> tuple[bool, bool]:
    """Return ``(explicit_tensology_mail, explicit_google_mail)`` honoring negations."""
    qlow = (text or "").lower()
    return (
        _positively_mentioned(qlow, _TENSOLOGY_MAIL_PATTERN),
        _positively_mentioned(qlow, _GOOGLE_MAIL_PATTERN),
    )


def mail_delete_request(text: str) -> bool:
    return bool(
        re.search(MAIL_DELETE_VERBS, text, re.IGNORECASE)
        and re.search(r"\b(?:e-?mails?|mails?|mail\s*shot|gmail|inbox)\b", text, re.IGNORECASE)
    )


def intent_groups_for_text(text: str) -> list[str]:
    """Names of the intent groups a request belongs to (ordered, no duplicates)."""
    from distr.core.agent.tool_intents import is_non_imperative_or_meta_utterance

    if is_non_imperative_or_meta_utterance(text or "", include_hypotheticals=False):
        return []
    qlow = (text or "").lower()
    groups: list[str] = []
    if DEVELOPMENT_GROUP.matches(qlow):
        groups.append("development")
    if WORK_STATUS_GROUP.matches(qlow):
        groups.append("work_status")
    if CONVERSATION_GROUP.matches(text or ""):
        groups.append("conversation")
    if MEDIA_GROUP.matches(qlow):
        groups.append("media")
    if MACHINE_GROUP.matches(qlow):
        groups.append("machine")
    if SCREEN_ACTUATOR_GROUP.matches(qlow):
        groups.append("screen_actuator")
    explicit_tensology_mail, explicit_google_mail = explicit_mail_providers(qlow)
    mail_delete = mail_delete_request(qlow)
    mail_triage_or_spam = bool(
        re.search(
            r"\b(?:spam|junk\s+mail|clean\s*up\s+(?:my\s+|the\s+)?(?:e-?mail|inbox|mail)|"
            r"(?:anything|what(?:'s|\s+is))\s+(?:that\s+is\s+)?(?:pressing|urgent)\b)",
            qlow,
            re.IGNORECASE,
        )
    )
    generic_mail_read = (
        not mail_delete
        and _has(qlow, ("mail", "email", "inbox"))
        and _has(qlow, ("check", "read", "show", "list", "new", "unread", "inbox", "fetch", "find", "get"))
        and not _has(qlow, ("send", "draft", "reply", "write"))
    )
    if explicit_tensology_mail:
        groups.append("tensology_mail")
    if explicit_google_mail:
        groups.append("google_workspace")
    if (generic_mail_read or mail_delete or mail_triage_or_spam) and not explicit_tensology_mail and not explicit_google_mail:
        groups.append("any_mail")
    if mail_triage_or_spam:
        groups.append("mail_attention")
    workspace_keywords = GMAIL_KEYWORDS + CALENDAR_KEYWORDS
    if (
        not explicit_tensology_mail
        and not generic_mail_read
        and _has(qlow, workspace_keywords)
        and "google_workspace" not in groups
    ):
        groups.append("google_workspace")
    if (
        _has(qlow, DELEGATED_SOURCE_KEYWORDS)
        and _has(qlow, workspace_keywords + DELEGATED_WORK_KEYWORDS)
        and _has(qlow, DELEGATED_HANDOFF_KEYWORDS + ("mouse", "keyboard", "copy", "paste"))
    ):
        groups.append("delegated")
    return groups


GROUP_TOOLS: dict[str, tuple[str, ...]] = {
    "development": DEVELOPMENT_TOOLS,
    "work_status": WORK_STATUS_TOOLS,
    "conversation": CONVERSATION_GROUP.tools,
    "media": MEDIA_GROUP.tools,
    "machine": MACHINE_GROUP.tools,
    "screen_actuator": SCREEN_ACTUATOR_GROUP.tools,
    "tensology_mail": ("tensology_workspace",),
    "any_mail": ("tensology_workspace", "google_workspace"),
    "mail_attention": ("initiative_attention", "development_control"),
    "google_workspace": ("google_workspace",),
    "delegated": ("delegated_workflow",),
}


def intent_tool_names(text: str) -> list[str]:
    names: list[str] = []
    for group in intent_groups_for_text(text):
        for tool in GROUP_TOOLS.get(group, ()):
            if tool not in names:
                names.append(tool)
    return names


def is_development_query(text: str) -> bool:
    return "development" in intent_groups_for_text(text)


def is_work_status_question(text: str) -> bool:
    """True for 'what's in flight / running / in progress / on the go' status questions."""
    return WORK_STATUS_GROUP.matches(text or "")


def is_base_jump_flight_intent(text: str) -> bool:
    """True only for explicit Base Jump / Flight Plan requests, never work-status questions."""
    raw = str(text or "")
    if is_work_status_question(raw):
        return False
    return bool(_FLIGHT_PLAN_INTENT_RE.search(raw))


def filter_tool_names_for_request(names: Sequence[str], text: str) -> list[str]:
    """Drop ``base_jump_flight`` unless the request is an actual Flight Plan intent."""
    offered = [name for name in names if name]
    if is_base_jump_flight_intent(text):
        return offered
    return [name for name in offered if name != "base_jump_flight"]


def offered_tool_names_for_text(text: str, available: Sequence[str] | None = None) -> list[str]:
    """Deterministic tools a status/flight request should be offered, without embeddings."""
    names = list(intent_tool_names(text))
    if is_base_jump_flight_intent(text) and "base_jump_flight" not in names:
        names.append("base_jump_flight")
    if available is not None:
        allowed = set(available)
        names = [name for name in names if name in allowed]
        if is_base_jump_flight_intent(text) and "base_jump_flight" in allowed and "base_jump_flight" not in names:
            names.append("base_jump_flight")
    return filter_tool_names_for_request(names, text)


# --- tool descriptions ------------------------------------------------------

MCP_SERVER_DESCRIPTIONS: dict[str, str] = {
    "laya": "Laya MCP: submit, route and track Laya jobs and their results.",
    "headroom": (
        "Headroom MCP: compress very large tool outputs or documents into a short reference and "
        "retrieve the full original text later; use for huge logs, long files, context budget."
    ),
    "composio": (
        "Composio MCP: act in connected third-party apps (Gmail, Slack, GitHub, Notion, Google "
        "Sheets, Linear, Jira and more) through Composio connected accounts."
    ),
}


def _humanize(name: str) -> str:
    return re.sub(r"[_\-]+", " ", name or "").strip()


def mcp_server_for_tool(tool: Any) -> str:
    server = str(getattr(tool, "_server_name", "") or "")
    if server:
        return server
    name = str(getattr(tool, "name", "") or "")
    if name.startswith("mcp__"):
        return name.split("__")[1] if name.count("__") >= 2 else ""
    return ""


def describe_tool(tool: Any, static: dict[str, str]) -> str:
    """Retrieval text for a tool: static map, then MCP server + own description."""
    class_name = type(tool).__name__
    desc = static.get(class_name)
    if desc:
        return desc
    own = str(getattr(tool, "description", "") or "").strip()
    name = str(getattr(tool, "name", "") or class_name)
    server = mcp_server_for_tool(tool)
    if server:
        server_key = next((key for key in MCP_SERVER_DESCRIPTIONS if key in server.lower()), "")
        mcp_tool = str(getattr(tool, "_mcp_tool_name", "") or name.split("__")[-1])
        prefix = MCP_SERVER_DESCRIPTIONS.get(server_key, f"{_humanize(server)} MCP server tool.")
        return " ".join(part for part in (prefix, f"Tool: {_humanize(mcp_tool)}.", own[:400]) if part)
    if own:
        return f"{_humanize(name)}: {own[:400]}"
    return class_name

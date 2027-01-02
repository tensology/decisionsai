"""
Google Workspace Tool for LangChain

This tool provides comprehensive access to Google Workspace services including:
- Gmail (check inbox, read, send, draft, reply, delete emails)
- Google Drive (list folders, read files, upload files, read PDFs)
- Google Calendar (create events, read events, check schedule)
- Google Docs (create from markdown)
"""

import json
import logging
import os
import re
from typing import Optional, Dict, Any

from langchain.tools import BaseTool
from pydantic import BaseModel, Field
from distr.core.agent.services.integrations.google_workspace import (
    GoogleWorkspaceConnector,
    _normalize_calendar_recurrence,
    _normalize_calendar_reminders,
)
from distr.core.agent.tools.base import LazyToolMixin

logger = logging.getLogger(__name__)

_GMAIL_EXACT_UNREAD_QUERIES = frozenset({
    "unread",
    "is:unread",
    "new",
    "unread inbox",
    "new email",
    "new emails",
})
_GMAIL_OPERATOR_RE = re.compile(
    r"(?i)(?:^|\s)-?(?:in|is|from|to|cc|bcc|subject|label|has|after|before|newer_than|older_than|filename|category|rfc822msgid):"
)
_GENERIC_SENDER_HINTS = frozenset({
    "dad", "father", "mom", "mum", "mother", "wife", "husband", "brother", "sister",
    "son", "daughter", "parents", "family", "boss", "client", "clients", "customer",
    "lawyer", "accountant", "doctor", "bank", "him", "her", "them", "someone", "anyone",
    "gmail", "mailshot", "email", "inbox", "today", "yesterday", "earlier", "now",
})


def _clean_sender_hint(raw: str) -> str:
    """Return a literal sender name/email hint, or '' for generic/relationship phrases like 'my father'."""
    hint = re.sub(r"\s+", " ", str(raw or "")).strip(" '\".,!?;:")
    if not hint:
        return ""
    hint = re.split(r"(?i)\b(?:please|can you|could you|in my|on my|about|regarding|for me|to me)\b", hint, maxsplit=1)[0].strip(" '\".,!?;:")
    lower = hint.lower()
    if not lower or lower.startswith(("my ", "the ", "a ", "an ", "this ", "that ", "last ")):
        return ""
    if lower in _GENERIC_SENDER_HINTS:
        return ""
    return hint


def _normalize_gmail_query(raw: Any) -> tuple[str, Optional[str]]:
    """Normalize a Gmail search query without corrupting Gmail operators like newer_than:7d.

    Returns ``(primary_query, fallback_query)`` where ``fallback_query`` searches all mail
    if an ``in:inbox`` search returns zero matches.
    """
    if raw is None:
        return "in:inbox", None
    query = str(raw).strip()
    if not query:
        return "in:inbox", None
    qlow = query.lower()
    if qlow in _GMAIL_EXACT_UNREAD_QUERIES:
        return "is:unread", None
    if _GMAIL_OPERATOR_RE.search(query):
        if qlow.startswith("in:inbox ") and len(query) > len("in:inbox "):
            return query, query[len("in:inbox "):].strip() or None
        return query, None
    return f"in:inbox {query}", query


def _normalize_calendar_events_raw(params: Dict[str, Any]) -> Any:
    """Resolve batch events from params, alternate keys, JSON string, or nested params.params."""
    raw = params.get("events")
    if raw in (None, ""):
        raw = params.get("calendar_events") or params.get("calendarEvents")
    inner = params.get("params")
    if raw in (None, "") and isinstance(inner, dict):
        raw = inner.get("events") or inner.get("calendar_events")
    if isinstance(raw, str):
        t = raw.strip()
        if not t:
            return None
        try:
            raw = json.loads(t)
        except (json.JSONDecodeError, ValueError):
            return None
    return raw


def _normalize_calendar_event_ids_raw(params: Dict[str, Any]) -> Any:
    """Resolve batch event_ids from params, alternate keys, JSON string, or nested params.params."""
    raw = params.get("event_ids")
    if raw in (None, ""):
        raw = params.get("eventIds") or params.get("ids")
    inner = params.get("params")
    if raw in (None, "") and isinstance(inner, dict):
        raw = inner.get("event_ids") or inner.get("eventIds") or inner.get("ids")
    if isinstance(raw, str):
        t = raw.strip()
        if not t:
            return None
        try:
            raw = json.loads(t)
        except (json.JSONDecodeError, ValueError):
            return None
    return raw


_CALENDAR_ACTION_ALIASES: Dict[str, str] = {
    "get_calendars": "list_calendars",
    "calendars": "list_calendars",
    "list_calendar": "list_calendars",
    "calendar_list": "list_calendars",
    "list_calendar_list": "list_calendars",
    "get_calendar_list": "list_calendars",
    "list_calendar_events": "get_calendar_events",
    "list_events": "get_calendar_events",
    "search_calendar_events": "get_calendar_events",
    "find_calendar_events": "get_calendar_events",
    "fetch_calendar_events": "get_calendar_events",
    "get_events": "get_calendar_events",
    "calendar_list_events": "get_calendar_events",
    "get_event": "get_calendar_event",
    "read_calendar_event": "get_calendar_event",
    "fetch_calendar_event": "get_calendar_event",
    "move_calendar_event": "update_calendar_event",
    "reschedule_calendar_event": "update_calendar_event",
    "edit_calendar_event": "update_calendar_event",
    "modify_calendar_event": "update_calendar_event",
    "patch_calendar_event": "update_calendar_event",
    "update_event": "update_calendar_event",
    "update_calendar_events": "update_calendar_events_batch",
    "batch_update_calendar_events": "update_calendar_events_batch",
    "move_calendar_events": "update_calendar_events_batch",
    "move_calendar_events_batch": "update_calendar_events_batch",
    "reschedule_calendar_events": "update_calendar_events_batch",
    "reschedule_calendar_events_batch": "update_calendar_events_batch",
    "edit_calendar_events_batch": "update_calendar_events_batch",
    "patch_calendar_events_batch": "update_calendar_events_batch",
    "add_calendar_event": "create_calendar_event",
    "create_event": "create_calendar_event",
    "add_calendar_events_batch": "create_calendar_events_batch",
    "create_events_batch": "create_calendar_events_batch",
    "batch_create_calendar_events": "create_calendar_events_batch",
    "remove_calendar_event": "delete_calendar_event",
    "delete_event": "delete_calendar_event",
    "remove_calendar_events_batch": "delete_calendar_events_batch",
    "delete_events_batch": "delete_calendar_events_batch",
    "batch_delete_calendar_events": "delete_calendar_events_batch",
}


def normalize_google_workspace_action_name(action: Optional[str]) -> Optional[str]:
    if not isinstance(action, str):
        return None
    cleaned = action.strip()
    if not cleaned:
        return None
    lowered = cleaned.lower()
    return _CALENDAR_ACTION_ALIASES.get(lowered, lowered)


def _normalize_calendar_updates_raw(params: Dict[str, Any]) -> Any:
    """Resolve batch calendar updates from params.updates, params.events, or JSON string."""
    raw = params.get("updates")
    if raw in (None, ""):
        raw = params.get("events") or params.get("calendar_updates") or params.get("calendarUpdates")
    inner = params.get("params")
    if raw in (None, "") and isinstance(inner, dict):
        raw = inner.get("updates") or inner.get("events")
    if isinstance(raw, str):
        t = raw.strip()
        if not t:
            return None
        try:
            raw = json.loads(t)
        except (json.JSONDecodeError, ValueError):
            return None
    return raw


def _resolve_google_workspace_action(
    action: Optional[str],
    params: Dict[str, Any],
    kwargs: Dict[str, Any],
    events: Optional[Any] = None,
    event_ids: Optional[Any] = None,
    updates: Optional[Any] = None,
) -> Optional[str]:
    """Infer action when models omit it or flatten params at the top level."""
    for candidate in (
        action,
        kwargs.get("action"),
        kwargs.get("operation"),
        params.get("action"),
        params.get("operation"),
    ):
        normalized = normalize_google_workspace_action_name(candidate)
        if normalized:
            return normalized

    merged = dict(params or {})
    for key, value in (kwargs or {}).items():
        if key not in ("action", "params", "last_user_message", "is_telegram_request", "events", "event_ids", "updates"):
            merged.setdefault(key, value)

    batch_updates = _normalize_calendar_updates_raw({**merged, "updates": updates})
    if isinstance(batch_updates, list) and batch_updates and all(
        isinstance(item, dict) and str(item.get("event_id") or "").strip() for item in batch_updates
    ):
        return "update_calendar_events_batch"

    batch_events = _normalize_calendar_events_raw({**merged, "events": events})
    if batch_events:
        return "create_calendar_events_batch"

    batch_event_ids = _normalize_calendar_event_ids_raw({**merged, "event_ids": event_ids})
    if isinstance(batch_event_ids, list) and batch_event_ids:
        return "delete_calendar_events_batch"

    if merged.get("event_id"):
        if any(
            merged.get(k) is not None
            for k in (
                "summary", "start_time", "end_time", "description", "location",
                "time_zone", "recurrence", "rrule", "reminders", "reminder_minutes",
            )
        ):
            return "update_calendar_event"
        return "get_calendar_event"

    if merged.get("summary") and merged.get("start_time") and merged.get("end_time"):
        return "create_calendar_event"

    if merged.get("message_id"):
        if merged.get("attachment_id") or merged.get("filename"):
            return "download_email_attachment"
        if merged.get("destination_dir") and not merged.get("attachment_id") and not merged.get("filename"):
            return "download_email_attachments"
        return "read_email"

    if merged.get("to") and merged.get("body"):
        return None  # A recipient and body do not distinguish a draft from a send.

    if merged.get("draft_id"):
        return "get_draft"

    if merged.get("email_type"):
        return "list_emails_by_type"

    if merged.get("file_path"):
        return "upload_to_drive"

    if merged.get("file_id"):
        if (merged.get("mime_type") or "").lower() == "application/pdf":
            return "read_pdf"
        return "read_drive_file"

    if merged.get("title") and merged.get("markdown_content"):
        return "create_doc_from_markdown"

    if merged.get("time_min") or merged.get("time_max"):
        return "get_calendar_events"

    if merged.get("query") is not None or merged.get("max_results") is not None:
        return "check_inbox"

    return None


class GoogleWorkspaceInput(BaseModel):
    """Input schema for Google Workspace tool."""

    action: str = Field(
        description="The action to perform. Options: 'connection_status', 'check_inbox', 'find_and_read_email', 'read_email', 'get_email', 'get_email_thread', 'gmail_to_ticket', 'send_email', 'draft_email', 'list_drafts', 'get_draft', 'list_emails_by_type', 'reply_email', 'delete_email', 'trash_emails', 'mark_as_spam', 'archive_email', 'mark_as_read', 'spam_summary', 'download_email_attachment', 'download_email_attachments', 'list_drive_folders', 'list_drive_files', 'read_drive_file', 'upload_to_drive', 'read_pdf', 'list_calendars', 'create_calendar_event', 'update_calendar_event', 'update_calendar_events_batch', 'delete_calendar_event', 'delete_calendar_events_batch', 'delete_calendar_events_matching', 'create_calendar_events_batch', 'get_calendar_event', 'get_calendar_events', 'get_schedule_tomorrow', 'get_schedule_this_week', 'create_doc_from_markdown'"
    )
    params: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Parameters for the action. For 'draft_email': {'to': 'email@example.com', 'subject': 'Subject text', 'body': 'Email body text', 'message_id': 'optional original Message ID when drafting a reply in the same Gmail thread'}. For 'send_email': same as draft_email plus optional 'cc' and 'bcc'. For 'check_inbox': optional 'max_results' (default 10) and 'query' (default 'in:inbox'). For 'create_calendar_events_batch', you may set params.events OR use the top-level 'events' field (recommended for large lists). For 'update_calendar_events_batch', pass params.updates OR top-level 'updates' (list of objects each with event_id and fields to update). For 'delete_calendar_events_batch', pass params.event_ids OR top-level 'event_ids'.",
    )
    # Declared so OpenAI-style tool JSON can pass events at top level; unknown extra keys are dropped by Pydantic.
    events: Optional[Any] = Field(
        default=None,
        description=(
            "Only for action='create_calendar_events_batch': non-empty list of objects, each with "
            "summary, start_time, end_time (ISO 8601 strings), optional description, location, time_zone, recurrence, and reminders. "
            "Prefer passing here instead of params.events so the full list is not stripped as an 'unknown' field."
        ),
    )
    events_file: Optional[str] = Field(
        default=None,
        description=(
            "Only for action='create_calendar_events_batch': path to a JSON file written by execute_code "
            "containing a list of event objects (or list of weekly batch lists). Supports up to 2000 events "
            "in one tool call with automatic chunking. Preferred for large protocols (>50 events)."
        ),
    )
    updates: Optional[Any] = Field(
        default=None,
        description=(
            "Only for action='update_calendar_events_batch': non-empty list of objects, each with "
            "event_id and any of summary, start_time, end_time (ISO 8601 strings), description, location, time_zone, recurrence, reminders."
        ),
    )
    event_ids: Optional[Any] = Field(
        default=None,
        description=(
            "Only for action='delete_calendar_events_batch': non-empty list of Google Calendar event IDs to delete in one call."
        ),
    )


class GoogleWorkspaceTool(LazyToolMixin, BaseTool):
    """Tool for interacting with Google Workspace services."""
    
    name: str = "google_workspace"
    description: str = (
        "GMAIL INBOX - Use this tool for Gmail operations when Google is connected.\n"
        "GOOGLE WORKSPACE TOOL - PRIMARY tool for ALL Google services when Google is connected.\n"
        "\n"
        "CRITICAL: If Google is connected, you MUST use this tool for ALL Google-related tasks.\n"
        "\n"
        "\n"
        "This tool handles:\n"
        "- Gmail email operations\n"
        "  * Check inbox, read emails, send emails, draft emails, reply to emails, delete emails\n"
        "- Google Calendar (create events, read events, check schedule)\n"
        "- Google Drive (list folders, read files, upload files, read PDFs)\n"
        "- Google Docs (create from markdown)\n"
        "- ANY Google Workspace product or service\n"
        "\n"
        "Use this tool when the user explicitly says Gmail or Google Workspace. For email without a named provider, prefer a project-linked source; configured Tensology Mail is handled by TensologyWorkspaceTool.\n"
        "For deletion, confirm the message and mailbox from the request or conversation. Mailshot uses tensology_workspace.\n"
        "\n"
        "AVAILABLE ACTIONS:\n"
        "\n"
        "CONNECTION:\n"
        "- 'connection_status': Verify the saved Google Workspace authentication before claiming Gmail, Calendar, or Drive is unavailable.\n"
        "\n"
        "GMAIL:\n"
                "- 'check_inbox': Check Gmail inbox - shows all inbox emails by default (params: max_results, query). Default query is 'in:inbox' to show all emails. Use 'is:unread' to show only unread emails. Each email includes a Message ID — use this ID with read_email.\n"
        "- 'find_and_read_email': Search Gmail by the identifying words the user gave and read the full body of the most recent match in one action (params: query, optional max_results). Prefer this when the user names an email by person, subject, topic, or its relationship to a calendar event. Never reuse the first unrelated inbox item.\n"
        "- 'read_email' or 'get_email': Read full email by Message ID from check_inbox. Includes attachment list with attachment_id values. (params: message_id)\n"
        "- 'get_email_thread': Read all messages in a Gmail thread chronologically (params: thread_id, or message_id to resolve its thread).\n"
        "- 'gmail_to_ticket': Convert a Gmail message or thread into a tracked DecisionsAI work intake / ticket in one step (params: thread_id or message_id or query; optional board_hint/board_name, project_hint/project_name, force_ticket=true).\n"
        "- 'download_email_attachment': Download one Gmail attachment to disk (default ~/Downloads). (params: message_id, attachment_id, filename; or message_id + filename to match). Optional destination_dir.\n"
        "- 'download_email_attachments': Download every attachment on an email to disk (default ~/Downloads). (params: message_id, optional destination_dir)\n"
        "- 'send_email': Send email (params: to, subject, body, body_type, cc, bcc)\n"
        "- 'draft_email': Create an unsent draft in Gmail (params: to, subject, body, optional body_type). For a reply, pass message_id from the original email to keep the draft in its thread.\n"
        "- 'list_drafts': List all draft emails (params: max_results, default=10). Returns list of drafts with details including draft_id.\n"
        "- 'get_draft': Get a specific draft by draft_id (params: draft_id). Returns full draft details including body.\n"
        "- 'list_emails_by_type': List emails by type (params: email_type, max_results). Types: 'sent', 'drafts', 'starred', 'important', 'unread', 'read', 'trash', 'spam'.\n"
        "- 'reply_email': Reply to email (params: message_id, body, body_type)\n"
        "- 'delete_email': Move one Gmail email to Trash (params: message_id)\n"
        "- 'trash_emails': Move multiple Gmail emails to Trash for inbox/spam cleanup (params: message_ids: list of message IDs)\n"
        "- 'mark_as_spam': Mark one or more Gmail emails as Spam and remove from Inbox (params: message_id or message_ids)\n"
        "- 'archive_email': Archive one or more Gmail emails (params: message_id or message_ids)\n"
        "- 'mark_as_read': Mark one or more Gmail emails as read (params: message_id or message_ids)\n"
        "- 'spam_summary': Check exact INBOX, SPAM, and TRASH counts plus recent spam subjects/senders (params: optional max_results)\n"
        "\n"
        "GOOGLE DRIVE:\n"
        "- 'list_drive_folders': List folders (params: folder_id, default='root')\n"
        "- 'list_drive_files': List files (params: folder_id, mime_type)\n"
        "- 'read_drive_file': Read file content (params: file_id)\n"
        "- 'upload_to_drive': Upload file (params: file_path, folder_id, name)\n"
        "- 'read_pdf': Read PDF from Drive (params: file_id)\n"
        "\n"
        "GOOGLE CALENDAR:\n"
        "- 'create_calendar_event': Create ONE event (params: summary, start_time, end_time, optional description, location, time_zone, recurrence, reminders). For repeating events, pass recurrence as an RFC 5545 rule list or string (e.g. [\"RRULE:FREQ=DAILY\"], \"RRULE:FREQ=WEEKLY;BYDAY=MO,WE,FR\", or \"daily\"). For advance alerts (e.g. 10 minutes prior), pass reminders (e.g. 10 for a 10-minute popup or [{\"method\": \"popup\", \"minutes\": 10}]) instead of creating a second reminder event.\n"
        "- 'update_calendar_event': Correct an existing event by the event_id returned from creation (params: event_id and any of summary, start_time, end_time, description, location, time_zone, recurrence, reminders). Pass recurrence=[] to remove recurrence. Use this for corrections; NEVER create a replacement event.\n"
        "- 'delete_calendar_event': Delete ONE event using its event_id (params: event_id, optional delete_series=true). For a recurring series, pass delete_series=true (or the master Recurring Event ID) to delete the entire series, or omit it with an instance ID to delete a single occurrence.\n"
        "- 'delete_calendar_events_batch': Delete a known list of event IDs in ONE tool call (pass event_ids=[...] at top level or in params.event_ids; optional delete_series=true; max 500 per call).\n"
        "- 'delete_calendar_events_matching': PREFERRED for bulk-deleting many matching events (e.g. a multi-week protocol) WITHOUT listing or copying hundreds of event IDs. Requires at least one specific filter: summary_prefix (e.g. 'Protocol'), summary_contains, or query/q; optional time_min, time_max, single_events=true, delete_series=false, dry_run=true (preview count, date range, and samples before deleting), max_events (default 500, max 1000). Paginates automatically.\n"
        "- 'create_calendar_events_batch': Create MANY events in ONE tool call. Pass inline 'events' OR 'events_file' (path to a JSON array or list of batch arrays written by execute_code — preferred for >50 events, supports up to 2000 events with automatic chunking). "
        "You MUST include a non-empty JSON array named events (top-level next to action is best). "
        "Shape: {\"action\":\"create_calendar_events_batch\",\"events\":[{\"summary\":\"...\",\"start_time\":\"2026-05-05T08:00:00\",\"end_time\":\"2026-05-05T08:45:00\",\"description\":\"optional\",\"recurrence\":[\"RRULE:FREQ=DAILY\"],\"reminders\":10}, ...]}. "
        "Alternatively params.events with the same array. Max 500 per call; split by week if larger. "
        "REQUIRED for multi-day protocols — do not call batch without the events array, and do not stop after one single event.\n"
        "- 'get_calendar_event': Inspect ONE event by event_id (params: event_id) to verify exact recurrence, reminders, start/end, and status.\n"
        "- 'get_calendar_events': Get events with automatic pagination (params: optional time_min, time_max, max_results, query/q to search by text, summary_prefix, summary_contains, compact=true, single_events=true; set single_events=false to inspect master recurring events and their RRULEs)\n"
        "- 'get_schedule_tomorrow': Get tomorrow's schedule (no params)\n"
        "- 'get_schedule_this_week': Get this week's schedule (no params)\n"
        "\n"
        "GOOGLE DOCS:\n"
        "- 'create_doc_from_markdown': Create Doc from markdown (params: title, markdown_content, folder_id)\n"
        "\n"
        "EXAMPLES (email = Gmail):\n"
        "- 'check my email' or 'check email' -> action='check_inbox' (shows all inbox emails)\n"
        "- 'check my inbox' or 'check inbox' -> action='check_inbox' (shows all inbox emails)\n"
        "- 'check my unread inbox' or 'check unread email' or 'check new email' -> action='check_inbox', params={'query': 'is:unread'} (shows only unread emails)\n"
        "- 'read my emails' or 'read emails' -> action='check_inbox' (shows all inbox emails)\n"
        "- 'read the latest email from Alice' -> action='check_inbox', params={'query': 'in:inbox from:\"Alice\"', 'max_results': 1}, then read_email with the returned Message ID\n"
        "- 'download the attachment from that email' -> action='read_email' with message_id to list attachments, then action='download_email_attachment' or action='download_email_attachments'\n"
        "- 'send email' or 'send an email' -> action='send_email' (email = Gmail)\n"
        "- 'send email to john@example.com' -> action='send_email', params={'to': 'john@example.com', 'subject': '...', 'body': '...'}\n"
        "- 'create a draft' or 'draft an email' or 'create draft email' -> action='draft_email', params={'to': '...', 'subject': '...', 'body': '...', 'message_id': 'original Message ID when replying to keep the draft in the same thread'}\n"
        "- 'create a draft to bob@bob.com about pineapples' -> action='draft_email', params={'to': 'bob@bob.com', 'subject': 'Thank you', 'body': 'Thank you for the pineapples.'}\n"
        "- 'list my drafts' or 'show my drafts' or 'get my drafts' -> action='list_drafts'\n"
        "- 'read the email about Neil' -> action='find_and_read_email', params={'query': 'Neil wedding'}\n"
        "- 'get the last draft' or 'open the last draft' -> action='list_drafts', params={'max_results': 1}, then use 'get_draft' with the draft_id\n"
        "- 'show my sent emails' -> action='list_emails_by_type', params={'email_type': 'sent'}\n"
        "- 'show my starred emails' -> action='list_emails_by_type', params={'email_type': 'starred'}\n"
        "- 'what's on my schedule tomorrow' -> action='get_schedule_tomorrow'\n"
        "- 'what's on my schedule this week' -> action='get_schedule_this_week'\n"
        "- 'create a google doc from this markdown' -> action='create_doc_from_markdown', params={'title': '...', 'markdown_content': '...'}\n"
        "- 'list my drive folders' -> action='list_drive_folders'\n"
        "- 'upload file to drive' -> action='upload_to_drive', params={'file_path': '/path/to/file'}\n"
        "\n"
        "REMEMBER: This tool has ABSOLUTE PRIORITY for ALL Google services (including email/Gmail) when Google is connected.\n"
        "Always check if Google is connected first, and if so, use this tool."
    )
    args_schema: type[BaseModel] = GoogleWorkspaceInput
    
    def __init__(self):
        super().__init__()

    def _lazy_init(self):
        object.__setattr__(self, 'connector', GoogleWorkspaceConnector())

    def normalize_tool_args(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Canonicalize model arguments before Pydantic validates the tool call."""
        normalized = dict(arguments or {})
        raw_params = normalized.get("params")
        if isinstance(raw_params, str):
            try:
                parsed = json.loads(raw_params)
            except (json.JSONDecodeError, ValueError):
                parsed = None
            if isinstance(parsed, dict):
                normalized["params"] = parsed

        params = normalized.get("params")
        if not isinstance(params, dict):
            params = {}
            normalized["params"] = params

        # Hoist flattened top-level keys into params before Pydantic strips unknown fields.
        _top_level_reserved = {
            "action", "params", "events", "event_ids",
            "last_user_message", "is_telegram_request",
        }
        for key in list(normalized.keys()):
            if key not in _top_level_reserved and normalized.get(key) is not None:
                params.setdefault(key, normalized.pop(key))

        action = _resolve_google_workspace_action(
            normalized.get("action"),
            params,
            normalized,
            normalized.get("events"),
            normalized.get("event_ids"),
        )
        if action:
            normalized["action"] = action

        from distr.core.human_engagement import remote_user_reply_text

        user_text = remote_user_reply_text(normalized.get("last_user_message", ""))
        existing_query = str(params.get("query") or "").strip()
        sender_match = re.search(
            r"(?i)\b(?:latest|last|newest)?\s*(?:email|message|one)?\s*from\s+"
            r"([^\n,.!?]+)",
            user_text,
        )
        if action == "check_inbox" and sender_match and not existing_query:
            sender_hint = _clean_sender_hint(sender_match.group(1))
            if sender_hint:
                params["query"] = f'in:inbox from:"{sender_hint}"'
                if re.search(r"(?i)\b(latest|last|newest)\b", user_text):
                    params["max_results"] = 1
        return normalized

    @staticmethod
    def _default_downloads_dir() -> str:
        return os.path.expanduser("~/Downloads")

    @staticmethod
    def _format_calendar_event(event: Dict[str, Any], *, include_status: bool = False) -> str:
        lines = [
            f"Event ID: {event.get('id', '')}",
            f"Summary: {event.get('summary', 'No Title')}",
        ]
        if include_status and event.get('status'):
            lines.append(f"Status: {event.get('status')}")
        start_obj = event.get('start') or {}
        end_obj = event.get('end') or {}
        start = start_obj.get('dateTime', start_obj.get('date', ''))
        end = end_obj.get('dateTime', end_obj.get('date', ''))
        lines.append(f"Start: {start}")
        lines.append(f"End: {end}")
        tz = start_obj.get('timeZone') or end_obj.get('timeZone')
        if tz:
            lines.append(f"TimeZone: {tz}")
        if event.get('recurrence'):
            rec = event.get('recurrence')
            rec_str = ", ".join(rec) if isinstance(rec, list) else str(rec)
            lines.append(f"Recurrence: {rec_str}")
        if event.get('recurringEventId'):
            lines.append(f"Recurring Event ID: {event.get('recurringEventId')}")
        reminders_obj = event.get('reminders')
        if isinstance(reminders_obj, dict) and reminders_obj.get('overrides'):
            rem_str = ", ".join(
                f"{o.get('method', 'popup')}:{o.get('minutes')}m"
                for o in reminders_obj.get('overrides') or []
                if isinstance(o, dict)
            )
            if rem_str:
                lines.append(f"Reminders: {rem_str}")
        if event.get('description'):
            lines.append(f"Description: {event.get('description')}")
        if event.get('location'):
            lines.append(f"Location: {event.get('location')}")
        return "\n".join(lines) + "\n"

    @staticmethod
    def _format_attachments_section(attachments: list) -> str:
        if not attachments:
            return "Attachments: none\n"
        lines = ["Attachments:"]
        for item in attachments:
            lines.append(
                f"  - {item.get('filename', 'attachment')} "
                f"(attachment_id={item.get('attachment_id', '')}, "
                f"mime_type={item.get('mime_type', '')}, size={item.get('size', 0)})"
            )
        lines.append(
            "Use download_email_attachment or download_email_attachments with the Message ID and attachment_id."
        )
        return "\n".join(lines) + "\n"

    def _resolve_email_attachment(
        self,
        message_id: str,
        attachment_id: Optional[str] = None,
        filename: Optional[str] = None,
    ) -> tuple[Optional[dict], Optional[str]]:
        """Resolve a single attachment record from message_id + id or filename."""
        if attachment_id and filename:
            return (
                {
                    "message_id": message_id,
                    "attachment_id": attachment_id,
                    "filename": filename,
                },
                None,
            )

        email = self.connector.get_email(message_id)
        if not email:
            return None, "Error: Could not retrieve email"

        attachments = email.get("attachments") or []
        if not attachments:
            return None, "No attachments found on this email."

        if attachment_id:
            for item in attachments:
                if item.get("attachment_id") == attachment_id:
                    return item, None
            return None, f"Error: No attachment with attachment_id={attachment_id!r} on this email."

        if filename:
            needle = filename.strip().lower()
            matches = [
                item for item in attachments
                if (item.get("filename") or "").strip().lower() == needle
            ]
            if len(matches) == 1:
                return matches[0], None
            if len(matches) > 1:
                return None, "Error: Multiple attachments match that filename. Use attachment_id."
            return None, f"Error: No attachment named {filename!r} on this email."

        if len(attachments) == 1:
            return attachments[0], None

        names = ", ".join(item.get("filename", "attachment") for item in attachments)
        return None, (
            "Error: This email has multiple attachments. "
            f"Specify attachment_id or filename. Available: {names}"
        )
    
    def _run(
        self,
        action: Optional[str] = None,
        params: Optional[Dict[str, Any]] = None,
        events: Optional[Any] = None,
        events_file: Optional[str] = None,
        event_ids: Optional[Any] = None,
        updates: Optional[Any] = None,
        **kwargs,
    ) -> str:
        """Execute Google Workspace action"""
        self._ensure_initialized()
        # Check connection status first
        if not self.connector.is_connected():
            return "Error: Google is not connected. Please connect your Google account in Settings > Third Party Vendors."
        
        # Handle params - it might be a string (JSON) or dict
        # LangChain tools receive params from JSON, which might be passed incorrectly
        if params is None:
            params = {}
        elif isinstance(params, str):
            # Try to parse as JSON
            try:
                params = json.loads(params)
                # Ensure it's still a dict after parsing
                if not isinstance(params, dict):
                    params = {}
            except (json.JSONDecodeError, ValueError):
                # If it's not valid JSON, treat it as a single value
                params = {'query': params} if action == 'check_inbox' else {}
        elif not isinstance(params, dict):
            # Convert other types to dict if possible
            # Log warning for debugging
            logger.warning(f"GoogleWorkspaceTool: params is not a dict, got {type(params)}: {params}")
            params = {}
        
        # Ensure params is always a dict before using .get()
        if not isinstance(params, dict):
            params = {}

        # LLMs often flatten nested params — merge any top-level kwargs into params
        # e.g. LLM passes {action: "read_email", message_id: "abc"} instead of
        #      {action: "read_email", params: {message_id: "abc"}}
        KNOWN_PARAM_KEYS = {
            'message_id', 'to', 'subject', 'body', 'body_type', 'cc', 'bcc',
            'draft_id', 'email_type', 'max_results', 'query', 'file_path',
            'folder_id', 'file_id', 'name', 'mime_type', 'summary',
            'event_id', 'event_ids', 'eventIds', 'ids',
            'start_time', 'end_time', 'description', 'location', 'time_min',
            'time_zone', 'recurrence', 'rrule', 'reminders', 'reminder_minutes',
            'single_events', 'delete_series', 'scope', 'q',
            'summary_contains', 'summary_prefix', 'dry_run', 'max_events', 'compact',
            'time_max', 'title', 'markdown_content', 'convert_to_google_doc',
            'events', 'events_file', 'calendar_events', 'calendarEvents',
            'attachment_id', 'filename', 'destination_dir',
        }
        for key in KNOWN_PARAM_KEYS:
            if key in kwargs and key not in params:
                params[key] = kwargs[key]
        # Also merge any unknown kwargs that aren't 'action' or 'params'
        for key, val in kwargs.items():
            if key not in ('action', 'params', 'last_user_message', 'is_telegram_request') and key not in params:
                params[key] = val

        # Batch calendar: models often pass `events` or `event_ids` at top level (must be on args_schema or Pydantic drops it).
        if events is None and kwargs.get("events") is not None:
            events = kwargs.get("events")
        if events is not None:
            pe = params.get("events")
            if pe in (None, [], ""):
                params["events"] = events
        if events_file is None and kwargs.get("events_file") is not None:
            events_file = kwargs.get("events_file")
        if events_file and not params.get("events_file"):
            params["events_file"] = events_file

        if event_ids is None and kwargs.get("event_ids") is not None:
            event_ids = kwargs.get("event_ids")
        if event_ids is not None:
            peids = params.get("event_ids")
            if peids in (None, [], ""):
                params["event_ids"] = event_ids

        if updates is None and kwargs.get("updates") is not None:
            updates = kwargs.get("updates")
        if updates is not None:
            pup = params.get("updates")
            if pup in (None, [], ""):
                params["updates"] = updates

        resolved_action = _resolve_google_workspace_action(action, params, kwargs, events, event_ids, updates)
        if not resolved_action:
            logger.warning(
                "GoogleWorkspaceTool: missing action (params_keys=%s kwargs_keys=%s)",
                list(params.keys()),
                list(kwargs.keys()),
            )
            return (
                "Error: action is required. Use draft_email for an unsent draft or send_email for an authorized send. For a single calendar entry use "
                "action='create_calendar_event' with summary, start_time, and end_time "
                "(ISO 8601). Example: "
                '{"action":"create_calendar_event","params":{"summary":"Visit Louis",'
                '"start_time":"2026-06-20T13:00:00","end_time":"2026-06-20T14:00:00"}}'
            )
        action = {
            "search_emails": "check_inbox",
            "list_calendar_events": "get_calendar_events",
        }.get(resolved_action, resolved_action)

        try:
            if action == 'connection_status':
                healthy, error = self.connector.connection_health()
                if healthy:
                    return "Google Workspace is connected and authentication is healthy. Gmail, Calendar, Drive, Docs, and Sheets are available."
                return f"Error: {error or 'Google Workspace authentication could not be verified. Reconnect the account in Settings.'}"

            # Gmail actions
            if action == 'check_inbox':
                max_results = max(1, int(params.get('max_results', 10) or 10))
                gmail_query, fallback_query = _normalize_gmail_query(params.get('query'))
                messages = self.connector.check_inbox(max_results=max_results, query=gmail_query)
                if not messages and not self.connector.last_error and fallback_query:
                    messages = self.connector.check_inbox(max_results=max_results, query=fallback_query)
                    if messages:
                        gmail_query = fallback_query
                if not messages and self.connector.last_error:
                    return f"Error: {self.connector.last_error}"
                if messages is None:
                    return "Error: Gmail API is not enabled. Please enable Gmail API in Google Cloud Console at https://console.cloud.google.com/apis/library/gmail.googleapis.com"
                if not messages:
                    return f"No emails found matching Gmail query: {gmail_query}."
                result = f"Found {len(messages)} email(s):\n\n"
                for msg in messages:
                    result += f"From: {msg.get('from', 'Unknown')}\n"
                    if msg.get('to'):
                        result += f"To: {msg.get('to')}\n"
                    result += f"Subject: {msg.get('subject', 'No Subject')}\n"
                    result += f"Snippet: {msg.get('snippet', '')}\n"
                    result += f"Date: {msg.get('date', '')}\n"
                    result += f"Message ID: {msg.get('id', '')}\n"
                    if msg.get('threadId'):
                        result += f"Thread ID: {msg.get('threadId')}\n"
                    if msg.get('labels'):
                        result += f"Labels: {', '.join(msg.get('labels'))}\n"
                    result += "\n"
                return result

            elif action == 'find_and_read_email':
                query = str(params.get('query') or '').strip()
                if not query:
                    return "Error: query is required to find and read a specific email. Use the person's name, sender, subject, or topic from the user's request."
                max_results = max(1, min(20, int(params.get('max_results', 5) or 5)))
                gmail_query, fallback_query = _normalize_gmail_query(query)
                messages = self.connector.check_inbox(max_results=max_results, query=gmail_query)
                if not messages and not self.connector.last_error and fallback_query:
                    messages = self.connector.check_inbox(max_results=max_results, query=fallback_query)
                if not messages and self.connector.last_error:
                    return f"Error: {self.connector.last_error}"
                if not messages:
                    return f"No emails found matching: {query}"
                email = messages[0]
                result = (
                    f"Matched {len(messages)} email(s); reading the most recent match.\n"
                    f"Message ID: {email.get('id', '')}\n"
                )
                if email.get("threadId"):
                    result += f"Thread ID: {email['threadId']}\n"
                result += f"From: {email.get('from', 'Unknown')}\n"
                if email.get("reply_to"):
                    result += f"Reply-To: {email['reply_to']}\n"
                result += (
                    f"To: {email.get('to', 'Unknown')}\n"
                    f"Subject: {email.get('subject', 'No Subject')}\n"
                    f"Date: {email.get('date', '')}\n"
                )
                if email.get("labels"):
                    result += f"Labels: {', '.join(email['labels'])}\n"
                result += "\n"
                result += self._format_attachments_section(email.get('attachments') or [])
                result += f"\nBody:\n{email.get('body', '')}\n"
                if len(messages) > 1:
                    result += f"\nOther matching emails ({len(messages) - 1} more):\n"
                    for extra in messages[1:]:
                        tid = extra.get("threadId") or ""
                        result += (
                            f"- Message ID: {extra.get('id', '')} | Thread ID: {tid} | "
                            f"Date: {extra.get('date', '')} | From: {extra.get('from', 'Unknown')} | "
                            f"Subject: {extra.get('subject', 'No Subject')}\n"
                        )
                return result
            
            elif action in ('read_email', 'get_email'):
                message_id = params.get('message_id') or params.get('id') or params.get('email_id')
                if not message_id:
                    logger.warning(f"read_email called without message_id. action={action}, params={params}, kwargs_keys={list(kwargs.keys())}")
                    return "Error: message_id is required. Please provide a message_id from the inbox listing."
                email = self.connector.get_email(message_id)
                if not email:
                    return "Error: Could not retrieve email"
                result = f"Message ID: {email.get('id', message_id)}\n"
                if email.get("threadId"):
                    result += f"Thread ID: {email['threadId']}\n"
                result += f"From: {email.get('from', 'Unknown')}\n"
                if email.get("reply_to"):
                    result += f"Reply-To: {email['reply_to']}\n"
                result += f"To: {email.get('to', 'Unknown')}\n"
                result += f"Subject: {email.get('subject', 'No Subject')}\n"
                result += f"Date: {email.get('date', '')}\n"
                if email.get("labels"):
                    result += f"Labels: {', '.join(email['labels'])}\n"
                result += "\n"
                result += self._format_attachments_section(email.get('attachments') or [])
                result += f"\nBody:\n{email.get('body', '')}\n"
                return result

            elif action == 'get_email_thread':
                thread_id = str(params.get('thread_id') or '').strip()
                message_id = str(params.get('message_id') or params.get('id') or params.get('email_id') or '').strip()
                if not thread_id and message_id:
                    email = self.connector.get_email(message_id)
                    if not email:
                        return "Error: Could not retrieve email to resolve thread_id."
                    thread_id = str(email.get('thread_id') or email.get('threadId') or '').strip()
                if not thread_id:
                    return "Error: thread_id (or message_id) is required for get_email_thread."
                messages = self.connector.get_email_thread(thread_id)
                if messages is None:
                    return "Error: Could not retrieve Gmail thread."
                if not messages:
                    return f"Gmail thread {thread_id} has no messages."
                lines = [f"Thread ID: {thread_id}", f"Messages: {len(messages)}", ""]
                for idx, msg in enumerate(messages, 1):
                    lines.append(f"--- Message {idx} ---")
                    lines.append(f"Message ID: {msg.get('id', '')}")
                    lines.append(f"From: {msg.get('from', 'Unknown')}")
                    if msg.get("to"):
                        lines.append(f"To: {msg.get('to')}")
                    lines.append(f"Subject: {msg.get('subject', 'No Subject')}")
                    lines.append(f"Date: {msg.get('date', '')}")
                    att = self._format_attachments_section(msg.get('attachments') or [])
                    if att:
                        lines.append(att.strip())
                    lines.append(f"Body:\n{msg.get('body', '')}\n")
                return "\n".join(lines)

            elif action == 'gmail_to_ticket':
                from distr.core.incoming.service import ingest_gmail_as_work

                thread_id = str(params.get('thread_id') or '').strip()
                message_id = str(params.get('message_id') or params.get('id') or params.get('email_id') or '').strip()
                query = str(params.get('query') or '').strip()
                board_hint = str(params.get('board_hint') or params.get('board_name') or '').strip()
                project_hint = str(params.get('project_hint') or params.get('project_name') or '').strip()
                force_ticket = bool(params.get('force_ticket', True))

                if not thread_id and not message_id and query:
                    found = self.connector.check_inbox(max_results=1, query=query) or []
                    if found:
                        message_id = str(found[0].get('id') or '').strip()
                        thread_id = str(found[0].get('thread_id') or found[0].get('threadId') or '').strip()

                messages = []
                if thread_id:
                    messages = self.connector.get_email_thread(thread_id) or []
                if not messages and message_id:
                    single = self.connector.get_email(message_id)
                    if single:
                        resolved_tid = str(single.get('thread_id') or single.get('threadId') or '').strip()
                        if resolved_tid:
                            thread_id = resolved_tid
                            messages = self.connector.get_email_thread(resolved_tid) or [single]
                        else:
                            messages = [single]
                if not messages:
                    return "Error: Could not find a matching Gmail message or thread. Provide thread_id, message_id, or query."

                latest = messages[-1]
                subject = str(latest.get('subject') or messages[0].get('subject') or 'Incoming Gmail thread').strip()
                sender = str(latest.get('from') or messages[0].get('from') or '').strip()
                msg_id = str(latest.get('id') or message_id or '').strip()
                combined_parts = []
                all_attachments = []
                for msg in messages:
                    who = str(msg.get('from') or 'Unknown').strip()
                    when = str(msg.get('date') or '').strip()
                    body_text = str(msg.get('body') or msg.get('snippet') or '').strip()
                    header = f"From: {who}" + (f" ({when})" if when else "")
                    combined_parts.append(f"{header}\n{body_text}".strip())
                    for att in (msg.get('attachments') or []):
                        if isinstance(att, dict):
                            all_attachments.append(att)
                combined_body = "\n\n---\n\n".join(part for part in combined_parts if part)
                outcome = ingest_gmail_as_work(
                    subject=subject,
                    body=combined_body,
                    message_id=msg_id,
                    thread_id=thread_id,
                    sender=sender,
                    board_hint=board_hint,
                    project_hint=project_hint,
                    force_ticket=force_ticket,
                    attachments=all_attachments or None,
                )
                return json.dumps(
                    {
                        "action": "gmail_to_ticket",
                        "thread_id": thread_id,
                        "message_id": msg_id,
                        "message_count": len(messages),
                        "subject": subject,
                        "result": outcome,
                    },
                    ensure_ascii=False,
                    default=str,
                )

            elif action == 'download_email_attachment':
                message_id = params.get('message_id') or params.get('id') or params.get('email_id')
                if not message_id:
                    return "Error: message_id is required."
                attachment_id = params.get('attachment_id')
                filename = params.get('filename')
                destination_dir = params.get('destination_dir') or self._default_downloads_dir()

                attachment, error = self._resolve_email_attachment(
                    message_id,
                    attachment_id=attachment_id,
                    filename=filename,
                )
                if error:
                    return error
                if not attachment:
                    return "Error: Could not resolve attachment."

                saved_path = self.connector.download_email_attachment(
                    message_id=message_id,
                    attachment_id=attachment.get('attachment_id', ''),
                    filename=attachment.get('filename', 'attachment'),
                    destination_dir=destination_dir,
                )
                if not saved_path:
                    return "Error: Failed to download attachment."
                return f"Saved attachment to {saved_path}"

            elif action == 'download_email_attachments':
                message_id = params.get('message_id') or params.get('id') or params.get('email_id')
                if not message_id:
                    return "Error: message_id is required."
                destination_dir = params.get('destination_dir') or self._default_downloads_dir()
                email = self.connector.get_email(message_id)
                if not email:
                    return "Error: Could not retrieve email"
                attachments = email.get('attachments') or []
                if not attachments:
                    return "No attachments found on this email."

                saved_paths = []
                for item in attachments:
                    saved_path = self.connector.download_email_attachment(
                        message_id=message_id,
                        attachment_id=item.get('attachment_id', ''),
                        filename=item.get('filename', 'attachment'),
                        destination_dir=destination_dir,
                    )
                    if saved_path:
                        saved_paths.append(saved_path)

                if not saved_paths:
                    return "Error: Failed to download attachments."
                if len(saved_paths) == 1:
                    return f"Saved attachment to {saved_paths[0]}"
                return "Saved attachments:\n" + "\n".join(f"- {path}" for path in saved_paths)
            
            elif action == 'send_email':
                to = params.get('to')
                subject = params.get('subject', '')
                body = params.get('body', '')
                body_type = params.get('body_type', 'plain')
                cc = params.get('cc')
                bcc = params.get('bcc')
                
                if not to:
                    return "Error: 'to' email address is required"

                try:
                    from distr.core.trust.mutations import guard_email_send

                    guard_email_send(
                        to=to,
                        subject=subject,
                        body=body,
                        body_type=body_type,
                        cc=cc,
                        bcc=bcc,
                        confirmation_token=params.get("confirmation_token"),
                        session_id=params.get("confirmation_session"),
                    )
                except Exception as exc:  # fail closed when a token is required and missing/invalid
                    return f"Error: {exc}"

                success = self.connector.send_email(to, subject, body, body_type, cc, bcc)
                return "Email sent successfully" if success else "Error: Failed to send email"
            
            elif action == 'draft_email':
                to = params.get('to')
                subject = params.get('subject', '')
                body = params.get('body', '')
                body_type = params.get('body_type', 'plain')
                
                logger.info(f"Draft email requested: to={to}, subject={subject}, body_length={len(body) if body else 0}")
                
                if not to:
                    logger.warning("Draft email failed: 'to' email address is required")
                    return "Error: 'to' email address is required"
                
                if not body:
                    logger.warning("Draft email: body is empty, but proceeding anyway")
                
                reply_msg_id = (
                    params.get("message_id")
                    or params.get("reply_to_message_id")
                    or params.get("in_reply_to")
                )
                if reply_msg_id:
                    draft_id = self.connector.draft_email(to, subject, body, body_type, message_id=str(reply_msg_id).strip())
                else:
                    draft_id = self.connector.draft_email(to, subject, body, body_type)
                if draft_id:
                    logger.info(f"Draft email created successfully: ID={draft_id}")
                    return f"Draft created successfully (ID: {draft_id})"
                else:
                    logger.error(f"Draft email failed: connector returned None")
                    return "Error: Failed to create draft. Check logs for details."
            
            elif action == 'list_drafts':
                max_results = max(1, int(params.get('max_results', 10) or 10))
                drafts = self.connector.list_drafts(max_results=max_results)
                if not drafts and self.connector.last_error:
                    return f"Error: {self.connector.last_error}"
                if drafts is None:
                    return "Error: Gmail API is not enabled. Please enable Gmail API in Google Cloud Console at https://console.cloud.google.com/apis/library/gmail.googleapis.com"
                if not drafts:
                    return "No drafts found."
                result = f"Found {len(drafts)} draft(s):\n\n"
                for i, draft in enumerate(drafts, 1):
                    result += f"Draft {i}:\n"
                    result += f"  Draft ID: {draft.get('draft_id', 'Unknown')}\n"
                    result += f"  To: {draft.get('to', 'Unknown')}\n"
                    result += f"  Subject: {draft.get('subject', 'No Subject')}\n"
                    result += f"  Snippet: {draft.get('snippet', '')}\n"
                    result += f"  Date: {draft.get('date', '')}\n\n"
                return result
            
            elif action == 'get_draft':
                draft_id = params.get('draft_id')
                if not draft_id:
                    return "Error: 'draft_id' is required"
                draft = self.connector.get_draft(draft_id)
                if not draft:
                    return "Error: Could not retrieve draft or draft not found"
                result = f"Draft ID: {draft.get('draft_id', 'Unknown')}\n"
                result += f"From: {draft.get('from', 'Unknown')}\n"
                result += f"To: {draft.get('to', 'Unknown')}\n"
                result += f"Subject: {draft.get('subject', 'No Subject')}\n"
                result += f"Date: {draft.get('date', '')}\n\n"
                result += f"Body:\n{draft.get('body', '')}\n"
                return result
            
            elif action == 'list_emails_by_type':
                email_type = params.get('email_type', 'sent')
                max_results = max(1, int(params.get('max_results', 10) or 10))
                messages = self.connector.list_emails_by_type(email_type, max_results)
                if not messages and self.connector.last_error:
                    return f"Error: {self.connector.last_error}"
                if messages is None:
                    return "Error: Gmail API is not enabled. Please enable Gmail API in Google Cloud Console at https://console.cloud.google.com/apis/library/gmail.googleapis.com"
                if not messages:
                    return f"No {email_type} emails found."
                result = f"Found {len(messages)} {email_type} email(s):\n\n"
                for msg in messages:
                    result += f"From: {msg.get('from', 'Unknown')}\n"
                    if msg.get('to'):
                        result += f"To: {msg.get('to')}\n"
                    result += f"Subject: {msg.get('subject', 'No Subject')}\n"
                    result += f"Snippet: {msg.get('snippet', '')}\n"
                    result += f"Date: {msg.get('date', '')}\n"
                    result += f"Message ID: {msg.get('id', '')}\n"
                    if msg.get('threadId'):
                        result += f"Thread ID: {msg.get('threadId')}\n"
                    if msg.get('labels'):
                        result += f"Labels: {', '.join(msg.get('labels'))}\n"
                    result += "\n"
                return result
            
            elif action == 'reply_email':
                message_id = params.get('message_id') or params.get('id')
                body = params.get('body', '')
                body_type = params.get('body_type', 'plain')
                
                if not message_id:
                    return "Error: message_id is required. Please provide a message_id from the inbox listing."
                
                reply_kwargs: Dict[str, Any] = {}
                if params.get('to'):
                    reply_kwargs['to'] = params['to']
                if params.get('subject'):
                    reply_kwargs['subject'] = params['subject']
                success = self.connector.reply_to_email(message_id, body, body_type, **reply_kwargs)
                if success:
                    return "Reply sent successfully"
                connector_error = str(getattr(self.connector, "last_error", "") or "").strip()
                return f"Error: {connector_error or 'Failed to send reply'}"
            
            elif action in ('delete_email', 'trash_email'):
                message_id = params.get('message_id') or params.get('id')
                if not message_id and (params.get('message_ids') or params.get('ids')):
                    raw_ids = params.get('message_ids') or params.get('ids') or []
                    if isinstance(raw_ids, str):
                        raw_ids = [item.strip() for item in raw_ids.split(',') if item.strip()]
                    if isinstance(raw_ids, list) and raw_ids:
                        outcome = self.connector.trash_emails(raw_ids)
                        if outcome["failed"]:
                            return (
                                f"Moved {outcome['count']} email(s) to Trash; "
                                f"failed on {len(outcome['failed'])} ({', '.join(outcome['failed'][:5])})."
                            )
                        return f"Moved {outcome['count']} email(s) to Trash successfully."
                if not message_id:
                    return "Error: message_id is required. Please provide a message_id from the inbox listing."
                
                success = self.connector.delete_email(message_id)
                return "Email moved to Trash successfully" if success else f"Error: Failed to move email to Trash ({self.connector.last_error or 'check Gmail connection'})"

            elif action in ('trash_emails', 'delete_emails'):
                raw_ids = params.get('message_ids') or params.get('ids') or []
                if isinstance(raw_ids, str):
                    raw_ids = [item.strip() for item in raw_ids.split(',') if item.strip()]
                if not isinstance(raw_ids, list) or not raw_ids:
                    return "Error: message_ids (non-empty list of Gmail message IDs) is required."
                outcome = self.connector.trash_emails(raw_ids)
                if outcome["failed"]:
                    return (
                        f"Moved {outcome['count']} email(s) to Trash; "
                        f"failed on {len(outcome['failed'])} ({', '.join(outcome['failed'][:5])})."
                    )
                return f"Moved {outcome['count']} email(s) to Trash successfully."

            elif action in ('mark_as_spam', 'mark_spam'):
                raw_ids = params.get('message_ids') or params.get('ids')
                if isinstance(raw_ids, str):
                    raw_ids = [item.strip() for item in raw_ids.split(',') if item.strip()]
                if not raw_ids and (params.get('message_id') or params.get('id')):
                    raw_ids = [params.get('message_id') or params.get('id')]
                if not isinstance(raw_ids, list) or not raw_ids:
                    return "Error: message_id or message_ids is required."
                failed = [str(mid).strip() for mid in raw_ids if not self.connector.mark_as_spam(str(mid).strip())]
                ok_count = len(raw_ids) - len(failed)
                if ok_count == 0:
                    err = str(getattr(self.connector, "last_error", "") or "").strip()
                    return f"Error: Failed to mark {len(raw_ids)} email(s) as Spam ({err or ', '.join(failed[:5])})."
                if failed:
                    return f"Marked {ok_count}/{len(raw_ids)} email(s) as Spam; failed on {', '.join(failed[:5])}."
                return f"Marked {ok_count}/{len(raw_ids)} email(s) as Spam."

            elif action == 'archive_email':
                raw_ids = params.get('message_ids') or params.get('ids')
                if isinstance(raw_ids, str):
                    raw_ids = [item.strip() for item in raw_ids.split(',') if item.strip()]
                if not raw_ids and (params.get('message_id') or params.get('id')):
                    raw_ids = [params.get('message_id') or params.get('id')]
                if not isinstance(raw_ids, list) or not raw_ids:
                    return "Error: message_id or message_ids is required."
                failed = [str(mid).strip() for mid in raw_ids if not self.connector.archive_email(str(mid).strip())]
                ok_count = len(raw_ids) - len(failed)
                if ok_count == 0:
                    err = str(getattr(self.connector, "last_error", "") or "").strip()
                    return f"Error: Failed to archive {len(raw_ids)} email(s) ({err or ', '.join(failed[:5])})."
                if failed:
                    return f"Archived {ok_count}/{len(raw_ids)} email(s); failed on {', '.join(failed[:5])}."
                return f"Archived {ok_count}/{len(raw_ids)} email(s)."

            elif action == 'mark_as_read':
                raw_ids = params.get('message_ids') or params.get('ids')
                if isinstance(raw_ids, str):
                    raw_ids = [item.strip() for item in raw_ids.split(',') if item.strip()]
                if not raw_ids and (params.get('message_id') or params.get('id')):
                    raw_ids = [params.get('message_id') or params.get('id')]
                if not isinstance(raw_ids, list) or not raw_ids:
                    return "Error: message_id or message_ids is required."
                failed = [str(mid).strip() for mid in raw_ids if not self.connector.mark_as_read(str(mid).strip())]
                ok_count = len(raw_ids) - len(failed)
                if ok_count == 0:
                    err = str(getattr(self.connector, "last_error", "") or "").strip()
                    return f"Error: Failed to mark {len(raw_ids)} email(s) as read ({err or ', '.join(failed[:5])})."
                if failed:
                    return f"Marked {ok_count}/{len(raw_ids)} email(s) as read; failed on {', '.join(failed[:5])}."
                return f"Marked {ok_count}/{len(raw_ids)} email(s) as read."

            elif action == 'spam_summary':
                max_results = max(1, min(int(params.get('max_results', 10) or 10), 25))
                counts = self.connector.get_label_counts(["INBOX", "SPAM", "TRASH"])
                spam_msgs = self.connector.list_emails_by_type("spam", max_results=max_results)
                return json.dumps(
                    {
                        "label_counts": counts,
                        "recent_spam": [
                            {
                                "id": m.get("id"),
                                "from": m.get("from"),
                                "subject": m.get("subject"),
                                "date": m.get("date"),
                                "snippet": m.get("snippet"),
                            }
                            for m in (spam_msgs or [])
                        ],
                    },
                    ensure_ascii=False,
                    default=str,
                )
            
            # Google Drive actions
            elif action == 'list_drive_folders':
                folder_id = params.get('folder_id', 'root')
                folders = self.connector.list_drive_folders(folder_id)
                if not folders and getattr(self.connector, "last_error", None):
                    return f"Error: {self.connector.last_error}"
                if not folders:
                    return "No folders found."
                result = f"Found {len(folders)} folder(s):\n\n"
                for folder in folders:
                    result += f"Name: {folder.get('name', 'Unknown')}\n"
                    result += f"ID: {folder.get('id', '')}\n"
                    result += f"Modified: {folder.get('modifiedTime', '')}\n\n"
                return result
            
            elif action == 'list_drive_files':
                folder_id = params.get('folder_id', 'root')
                mime_type = params.get('mime_type')
                files = self.connector.list_drive_files(folder_id, mime_type)
                if not files and getattr(self.connector, "last_error", None):
                    return f"Error: {self.connector.last_error}"
                if not files:
                    return "No files found."
                result = f"Found {len(files)} file(s):\n\n"
                for file in files:
                    result += f"Name: {file.get('name', 'Unknown')}\n"
                    result += f"ID: {file.get('id', '')}\n"
                    result += f"Type: {file.get('mimeType', '')}\n"
                    if file.get('size'):
                        result += f"Size: {file.get('size')} bytes\n"
                    result += f"Modified: {file.get('modifiedTime', '')}\n\n"
                return result
            
            elif action == 'read_drive_file':
                file_id = params.get('file_id')
                if not file_id:
                    return "Error: file_id is required"
                
                content = self.connector.read_drive_file(file_id)
                if content is None:
                    return "Error: Could not read file. Please ensure Google Drive API is enabled in Google Cloud Console at https://console.cloud.google.com/apis/library/drive.googleapis.com"
                return content if content else "Error: Could not read file"
            
            elif action == 'upload_to_drive':
                file_path = params.get('file_path')
                folder_id = params.get('folder_id', 'root')
                name = params.get('name')
                convert_to_google_doc = bool(params.get('convert_to_google_doc', False))
                
                if not file_path:
                    return "Error: file_path is required"
                
                file_id = self.connector.upload_to_drive(
                    file_path, folder_id, name, convert_to_google_doc=convert_to_google_doc
                )
                if file_id:
                    return f"File uploaded successfully (ID: {file_id})"
                connector_error = str(getattr(self.connector, "last_error", "") or "").strip()
                return f"Error: {connector_error or 'Failed to upload file'}"
            
            elif action == 'read_pdf':
                file_id = params.get('file_id')
                if not file_id:
                    return "Error: file_id is required"
                
                content = self.connector.read_pdf_from_drive(file_id)
                if content:
                    return content
                connector_error = str(getattr(self.connector, "last_error", "") or "").strip()
                return f"Error: {connector_error or 'Could not read PDF'}"
            
            # Google Calendar actions
            elif action == 'create_calendar_event':
                from datetime import datetime

                _create_allowed = {
                    'summary', 'start_time', 'end_time', 'description',
                    'location', 'time_zone', 'recurrence', 'rrule',
                    'reminders', 'reminder_minutes',
                    'last_user_message', 'is_telegram_request',
                }
                unsupported = sorted(k for k in params.keys() if k not in _create_allowed and params.get(k) is not None)
                if unsupported:
                    return (
                        f"Error: Unsupported parameter(s) for create_calendar_event: {', '.join(unsupported)}. "
                        "Supported fields: summary, start_time, end_time, description, location, time_zone, recurrence, reminders."
                    )

                summary = params.get('summary')
                start_time_str = params.get('start_time')
                end_time_str = params.get('end_time')
                description = params.get('description')
                location = params.get('location')
                
                if not summary or not start_time_str or not end_time_str:
                    return "Error: summary, start_time, and end_time are required"
                
                try:
                    start_time = datetime.fromisoformat(start_time_str)
                    end_time = datetime.fromisoformat(end_time_str)
                except (ValueError, TypeError):
                    return "Error: Invalid date format. Use ISO format (YYYY-MM-DDTHH:MM:SS)"
                if end_time <= start_time:
                    return "Error: end_time must be after start_time"

                raw_recurrence = params.get('recurrence')
                if raw_recurrence is None:
                    raw_recurrence = params.get('rrule')
                raw_reminders = params.get('reminders')
                if raw_reminders is None:
                    raw_reminders = params.get('reminder_minutes')
                try:
                    norm_recurrence = _normalize_calendar_recurrence(raw_recurrence)
                    norm_reminders = _normalize_calendar_reminders(raw_reminders)
                except ValueError as exc:
                    return f"Error: {exc}"
                
                time_zone = params.get('time_zone')
                create_kwargs: Dict[str, Any] = {}
                if norm_recurrence:
                    create_kwargs['recurrence'] = norm_recurrence
                if norm_reminders is not None:
                    create_kwargs['reminders'] = norm_reminders
                event_id = self.connector.create_calendar_event(
                    summary,
                    start_time,
                    end_time,
                    description,
                    location,
                    time_zone,
                    **create_kwargs,
                )
                if event_id:
                    try:
                        from distr.core.agent.working_entity_ledger import record_entities

                        record_entities(
                            params.get("chat_id"),
                            provider="google_calendar",
                            entity_type="calendar_event",
                            items=[
                                {
                                    "event_id": event_id,
                                    "summary": summary,
                                    "start_time": start_time,
                                    "end_time": end_time,
                                }
                            ],
                            action="create",
                        )
                    except Exception:
                        pass
                    details = [
                        f"ID: {event_id}",
                        f"start={start_time.isoformat()}",
                        f"end={end_time.isoformat()}",
                    ]
                    if norm_recurrence:
                        details.append(f"recurrence={','.join(norm_recurrence)}")
                    if norm_reminders is not None:
                        overrides = norm_reminders.get("overrides") or []
                        if overrides:
                            rem_desc = ",".join(
                                f"{o['method']}:{o['minutes']}m" for o in overrides
                            )
                            details.append(f"reminders={rem_desc}")
                        elif norm_reminders.get("useDefault"):
                            details.append("reminders=default")
                    return f"Event created successfully ({'; '.join(details)})"
                connector_error = str(getattr(self.connector, "last_error", "") or "").strip()
                if connector_error:
                    return f"Error: {connector_error}"
                return "Error: Calendar API failed to create the event. Verify the event fields and connection."

            elif action == 'update_calendar_event':
                from datetime import datetime

                _update_allowed = {
                    'event_id', 'summary', 'start_time', 'end_time',
                    'description', 'location', 'time_zone',
                    'recurrence', 'rrule', 'reminders', 'reminder_minutes',
                    'last_user_message', 'is_telegram_request',
                }
                unsupported = sorted(k for k in params.keys() if k not in _update_allowed and params.get(k) is not None)
                if unsupported:
                    return (
                        f"Error: Unsupported parameter(s) for update_calendar_event: {', '.join(unsupported)}. "
                        "Supported fields: event_id, summary, start_time, end_time, description, location, time_zone, recurrence, reminders."
                    )

                event_id = str(params.get('event_id') or '').strip()
                if not event_id:
                    return "Error: event_id is required to update a calendar event"

                def _optional_datetime(key: str):
                    value = params.get(key)
                    if value in (None, ""):
                        return None
                    try:
                        return datetime.fromisoformat(value)
                    except (ValueError, TypeError):
                        raise ValueError(f"Invalid {key} format. Use ISO format (YYYY-MM-DDTHH:MM:SS)")

                try:
                    start_time = _optional_datetime('start_time')
                    end_time = _optional_datetime('end_time')
                except ValueError as exc:
                    return f"Error: {exc}"
                if start_time is not None and end_time is not None and end_time <= start_time:
                    return "Error: end_time must be after start_time"

                has_recurrence = 'recurrence' in params or 'rrule' in params
                raw_recurrence = params.get('recurrence') if 'recurrence' in params else params.get('rrule')
                has_reminders = 'reminders' in params or 'reminder_minutes' in params
                raw_reminders = params.get('reminders') if 'reminders' in params else params.get('reminder_minutes')
                try:
                    norm_recurrence = _normalize_calendar_recurrence(raw_recurrence) if has_recurrence else None
                    norm_reminders = _normalize_calendar_reminders(raw_reminders) if has_reminders else None
                except ValueError as exc:
                    return f"Error: {exc}"

                update_kwargs: Dict[str, Any] = {
                    'summary': params.get('summary'),
                    'start_time': start_time,
                    'end_time': end_time,
                    'description': params.get('description'),
                    'location': params.get('location'),
                    'time_zone': params.get('time_zone'),
                }
                if has_recurrence:
                    update_kwargs['recurrence'] = norm_recurrence
                if has_reminders:
                    update_kwargs['reminders'] = norm_reminders

                updated = self.connector.update_calendar_event(event_id, **update_kwargs)
                if updated:
                    try:
                        from distr.core.agent.working_entity_ledger import record_entities

                        record_entities(
                            params.get("chat_id"),
                            provider="google_calendar",
                            entity_type="calendar_event",
                            items=[
                                {
                                    "event_id": event_id,
                                    "summary": params.get("summary") or "",
                                    "start_time": start_time,
                                    "end_time": end_time,
                                }
                            ],
                            action="update",
                        )
                    except Exception:
                        pass
                    details = [f"ID: {event_id}"]
                    if has_recurrence and norm_recurrence is not None:
                        details.append(
                            f"recurrence={','.join(norm_recurrence) if norm_recurrence else 'none'}"
                        )
                    if has_reminders and norm_reminders is not None:
                        overrides = norm_reminders.get("overrides") or []
                        if overrides:
                            rem_desc = ",".join(
                                f"{o['method']}:{o['minutes']}m" for o in overrides
                            )
                            details.append(f"reminders={rem_desc}")
                        elif norm_reminders.get("useDefault"):
                            details.append("reminders=default")
                    return f"Calendar event updated successfully ({'; '.join(details)})"
                connector_error = str(getattr(self.connector, "last_error", "") or "").strip()
                return f"Error: {connector_error or 'Failed to update calendar event'}"

            elif action == 'update_calendar_events_batch':
                from datetime import datetime
                from distr.core.agent.working_entity_ledger import record_entities, verify_batch_coverage

                raw_updates = _normalize_calendar_updates_raw(params)
                if not raw_updates or not isinstance(raw_updates, list):
                    return (
                        "Error: No update list received. Pass a non-empty JSON array as top-level \"updates\" "
                        "or params.updates. Each object needs event_id and at least one field to update "
                        "(summary, start_time, end_time, description, location, time_zone, recurrence, reminders)."
                    )
                max_batch = 500
                if len(raw_updates) > max_batch:
                    return f"Error: at most {max_batch} events per batch update; got {len(raw_updates)}."

                def _parse_iso_opt(s: Any) -> datetime | None:
                    if s in (None, ""):
                        return None
                    if isinstance(s, datetime):
                        return s
                    if not isinstance(s, str):
                        raise ValueError("must be an ISO 8601 datetime string")
                    t = s.strip()
                    if t.endswith("Z"):
                        t = t[:-1] + "+00:00"
                    return datetime.fromisoformat(t)

                parsed_updates: list[dict[str, Any]] = []
                parse_errors: list[str] = []
                requested_ids: list[str] = []
                for idx, item in enumerate(raw_updates):
                    if not isinstance(item, dict):
                        parse_errors.append(f"[{idx}] not an object")
                        continue
                    eid = str(item.get("event_id") or item.get("id") or "").strip()
                    if not eid:
                        parse_errors.append(f"[{idx}] missing event_id")
                        continue
                    requested_ids.append(eid)
                    try:
                        st = _parse_iso_opt(item.get("start_time"))
                        et = _parse_iso_opt(item.get("end_time"))
                    except (ValueError, TypeError) as exc:
                        parse_errors.append(f"[{idx}] id={eid}: invalid datetime ({exc})")
                        continue
                    if st is not None and et is not None and et <= st:
                        parse_errors.append(f"[{idx}] id={eid}: end_time must be after start_time")
                        continue
                    has_rec = "recurrence" in item or "rrule" in item
                    has_rem = "reminders" in item or "reminder_minutes" in item
                    try:
                        ev_rec = (
                            _normalize_calendar_recurrence(item.get("recurrence") if "recurrence" in item else item.get("rrule"))
                            if has_rec
                            else None
                        )
                        ev_rem = (
                            _normalize_calendar_reminders(item.get("reminders") if "reminders" in item else item.get("reminder_minutes"))
                            if has_rem
                            else None
                        )
                    except ValueError as exc:
                        parse_errors.append(f"[{idx}] id={eid}: {exc}")
                        continue
                    entry: dict[str, Any] = {
                        "_batch_index": idx,
                        "event_id": eid,
                        "summary": item.get("summary"),
                        "start_time": st,
                        "end_time": et,
                        "description": item.get("description"),
                        "location": item.get("location"),
                        "time_zone": item.get("time_zone"),
                    }
                    if has_rec:
                        entry["recurrence"] = ev_rec
                    if has_rem:
                        entry["reminders"] = ev_rem
                    parsed_updates.append(entry)

                if parse_errors and not parsed_updates:
                    return "Error: no valid calendar updates to apply.\n" + "\n".join(parse_errors)

                rows = self.connector.update_calendar_events_batch(parsed_updates)
                succeeded_ids = [r["event_id"] for r in rows if r.get("updated") and r.get("event_id")]
                unknown_ids = [
                    r["event_id"] for r in rows
                    if not r.get("updated") and r.get("event_id") and (
                        r.get("unknown") or "timeout" in str(r.get("error") or "").lower()
                    )
                ]
                unknown_set = set(unknown_ids)
                failed_ids = [
                    r["event_id"] for r in rows
                    if not r.get("updated") and r.get("event_id") and r["event_id"] not in unknown_set
                ]
                coverage = verify_batch_coverage(requested_ids, succeeded_ids, failed_ids, unknown_ids)

                # Record successfully updated events in the Working Entity Ledger.
                ledger_items = []
                by_idx = {u["_batch_index"]: u for u in parsed_updates}
                for r in rows:
                    if not r.get("updated"):
                        continue
                    src = by_idx.get(r.get("index"), {})
                    ledger_items.append(
                        {
                            "event_id": r["event_id"],
                            "summary": src.get("summary") or r.get("summary") or "",
                            "start_time": src.get("start_time"),
                            "end_time": src.get("end_time"),
                        }
                    )
                if ledger_items:
                    try:
                        record_entities(
                            params.get("chat_id"),
                            provider="google_calendar",
                            entity_type="calendar_event",
                            items=ledger_items,
                            action="update",
                            account=str(params.get("account") or getattr(self.connector, "account_email", "") or ""),
                            container=str(params.get("calendar_id") or "primary"),
                        )
                    except Exception:
                        pass

                total_req = len(raw_updates)
                ok_count = len(succeeded_ids)
                fail_count = total_req - ok_count
                if coverage["complete"] and not parse_errors:
                    header = f"Batch calendar update: updated {ok_count} of {total_req} event(s)."
                else:
                    unresolved = coverage["missing_ids"] + coverage["failed_ids"] + coverage["unknown_ids"]
                    unknown_note = (
                        f" Unknown/timeout IDs (reconcile before retry): {', '.join(coverage['unknown_ids'])}."
                        if coverage["unknown_ids"]
                        else ""
                    )
                    header = (
                        f"PARTIAL BATCH UPDATE: updated {ok_count} of {total_req} event(s); "
                        f"{fail_count} failed, skipped, or unknown. Unresolved IDs: "
                        f"{', '.join(unresolved) or 'see below'}.{unknown_note}"
                    )
                lines = [header]
                if parse_errors:
                    lines.append("Skipped invalid input rows:")
                    lines.extend(parse_errors)
                for r in rows:
                    eid = r.get("event_id") or ""
                    if r.get("updated"):
                        lines.append(f"  [{r['index']}] OK id={eid}")
                    elif eid in unknown_set:
                        lines.append(f"  [{r['index']}] UNKNOWN id={eid} (reconcile before retry) - {r.get('error', 'timeout')}")
                    else:
                        lines.append(f"  [{r['index']}] FAILED id={eid} - {r.get('error', 'unknown')}")
                return "\n".join(lines)

            elif action == 'delete_calendar_event':
                raw_batch_ids = _normalize_calendar_event_ids_raw(params)
                event_id = str(params.get('event_id') or '').strip()
                raw_delete_series = params.get('delete_series')
                if raw_delete_series is None and isinstance(params.get('scope'), str):
                    raw_delete_series = params.get('scope').strip().lower() in ('series', 'all', 'master', 'recurring')
                delete_series = (
                    raw_delete_series.strip().lower() in ('true', '1', 'yes')
                    if isinstance(raw_delete_series, str)
                    else bool(raw_delete_series)
                )
                if not event_id and isinstance(raw_batch_ids, list) and raw_batch_ids:
                    clean_ids = [str(eid).strip() for eid in raw_batch_ids if str(eid or "").strip()]
                    if not clean_ids:
                        return "Error: event_ids contained no valid IDs."
                    rows = (
                        self.connector.delete_calendar_events_batch(clean_ids, delete_series=True)
                        if delete_series
                        else self.connector.delete_calendar_events_batch(clean_ids)
                    )
                    ok = sum(1 for r in rows if r.get("deleted"))
                    fail = len(rows) - ok
                    lines = [
                        f"Batch calendar delete: deleted {ok} event(s), failed {fail}, input ids {len(clean_ids)}."
                    ]
                    for r in rows:
                        if r.get("deleted"):
                            lines.append(f"  [{r['index']}] OK deleted id={r['event_id']}")
                        else:
                            lines.append(
                                f"  [{r['index']}] FAILED id={r['event_id']} — {r.get('error', 'unknown')}"
                            )
                    return "\n".join(lines)
                if not event_id:
                    return "Error: event_id is required to delete a calendar event"
                deleted = (
                    self.connector.delete_calendar_event(event_id, delete_series=True)
                    if delete_series
                    else self.connector.delete_calendar_event(event_id)
                )
                if deleted:
                    if delete_series:
                        return f"Calendar recurring series deleted successfully (ID: {event_id})"
                    return f"Calendar event deleted successfully (ID: {event_id})"
                connector_error = str(getattr(self.connector, "last_error", "") or "").strip()
                return f"Error: {connector_error or 'Failed to delete calendar event'}"

            elif action == 'delete_calendar_events_batch':
                raw_ids = _normalize_calendar_event_ids_raw(params)
                if not raw_ids or not isinstance(raw_ids, list):
                    return (
                        "Error: No event_ids list received. Pass a non-empty JSON array as top-level \"event_ids\" "
                        "or as params.event_ids."
                    )
                max_batch = 500
                if len(raw_ids) > max_batch:
                    return f"Error: at most {max_batch} event_ids per batch; got {len(raw_ids)}. Split into multiple calls."
                clean_ids = [str(eid).strip() for eid in raw_ids if str(eid or "").strip()]
                if not clean_ids:
                    return "Error: event_ids contained no valid IDs."
                raw_delete_series = params.get('delete_series')
                if raw_delete_series is None and isinstance(params.get('scope'), str):
                    raw_delete_series = params.get('scope').strip().lower() in ('series', 'all', 'master', 'recurring')
                delete_series = (
                    raw_delete_series.strip().lower() in ('true', '1', 'yes')
                    if isinstance(raw_delete_series, str)
                    else bool(raw_delete_series)
                )
                rows = (
                    self.connector.delete_calendar_events_batch(clean_ids, delete_series=True)
                    if delete_series
                    else self.connector.delete_calendar_events_batch(clean_ids)
                )
                ok = sum(1 for r in rows if r.get("deleted"))
                fail = len(rows) - ok
                lines = [
                    f"Batch calendar delete: deleted {ok} event(s), failed {fail}, input ids {len(clean_ids)}."
                ]
                if len(rows) <= 30:
                    for r in rows:
                        if r.get("deleted"):
                            lines.append(f"  [{r['index']}] OK deleted id={r['event_id']}")
                        else:
                            lines.append(
                                f"  [{r['index']}] FAILED id={r['event_id']} — {r.get('error', 'unknown')}"
                            )
                else:
                    failed_rows = [r for r in rows if not r.get("deleted")]
                    for r in failed_rows[:10]:
                        lines.append(
                            f"  [{r['index']}] FAILED id={r['event_id']} — {r.get('error', 'unknown')}"
                        )
                    if len(failed_rows) > 10:
                        lines.append(f"  ... and {len(failed_rows) - 10} more failure(s).")
                return "\n".join(lines)

            elif action == 'delete_calendar_events_matching':
                from datetime import datetime

                query = params.get('query') or params.get('q')
                summary_contains = params.get('summary_contains')
                summary_prefix = params.get('summary_prefix')
                time_min_str = params.get('time_min')
                time_max_str = params.get('time_max')
                max_events = max(1, min(int(params.get('max_events', 500) or 500), 1000))

                time_min = None
                time_max = None
                if time_min_str:
                    try:
                        time_min = datetime.fromisoformat(str(time_min_str).replace("Z", "+00:00"))
                    except (ValueError, TypeError):
                        return "Error: Invalid time_min format"
                if time_max_str:
                    try:
                        time_max = datetime.fromisoformat(str(time_max_str).replace("Z", "+00:00"))
                    except (ValueError, TypeError):
                        return "Error: Invalid time_max format"

                raw_single_events = params.get('single_events', True)
                if isinstance(raw_single_events, str):
                    single_events = raw_single_events.strip().lower() not in ('false', '0', 'no')
                else:
                    single_events = bool(raw_single_events)

                raw_delete_series = params.get('delete_series', False)
                if raw_delete_series is None and isinstance(params.get('scope'), str):
                    raw_delete_series = params.get('scope').strip().lower() in ('series', 'all', 'master', 'recurring')
                delete_series = (
                    raw_delete_series.strip().lower() in ('true', '1', 'yes')
                    if isinstance(raw_delete_series, str)
                    else bool(raw_delete_series)
                )

                raw_dry_run = params.get('dry_run', False)
                dry_run = (
                    raw_dry_run.strip().lower() in ('true', '1', 'yes')
                    if isinstance(raw_dry_run, str)
                    else bool(raw_dry_run)
                )

                try:
                    summary_data = self.connector.delete_calendar_events_matching(
                        query=str(query).strip() if query else None,
                        summary_contains=str(summary_contains).strip() if summary_contains else None,
                        summary_prefix=str(summary_prefix).strip() if summary_prefix else None,
                        time_min=time_min,
                        time_max=time_max,
                        single_events=single_events,
                        delete_series=delete_series,
                        dry_run=dry_run,
                        max_events=max_events,
                    )
                except (ValueError, RuntimeError) as exc:
                    return f"Error: {exc}"

                matched_count = int(summary_data.get("matched", 0))
                if matched_count == 0:
                    return "No matching calendar events found."

                date_span = ""
                if summary_data.get("first_start") and summary_data.get("last_start"):
                    date_span = f" ({summary_data['first_start']} to {summary_data['last_start']})"

                if dry_run:
                    lines = [
                        f"Dry run: matched {matched_count} calendar event(s){date_span}."
                    ]
                    if summary_data.get("target_count") != matched_count:
                        lines.append(
                            f"Unique delete targets (with delete_series={delete_series}): {summary_data['target_count']}."
                        )
                    samples = summary_data.get("samples") or []
                    if samples:
                        lines.append("Sample matches:")
                        for s in samples[:10]:
                            lines.append(f"  - {s.get('start', '')} | {s.get('summary', 'No Title')}")
                    if summary_data.get("has_more"):
                        lines.append(
                            f"Note: more than {max_events} matching events exist in this range."
                        )
                    lines.append(
                        "Call delete_calendar_events_matching with dry_run=false and the same filter to delete them."
                    )
                    return "\n".join(lines)

                deleted_count = int(summary_data.get("deleted", 0))
                failed_count = int(summary_data.get("failed", 0))
                target_count = int(summary_data.get("target_count", matched_count))
                lines = [
                    f"Deleted {deleted_count} of {target_count} matching calendar event(s) "
                    f"({failed_count} failed{'; ' + date_span.strip(' ()') if date_span else ''})."
                ]
                samples = summary_data.get("samples") or []
                if samples:
                    lines.append("Sample matched events:")
                    for s in samples[:8]:
                        lines.append(f"  - {s.get('start', '')} | {s.get('summary', 'No Title')}")
                errs = summary_data.get("errors") or []
                if errs:
                    lines.append("Errors:")
                    for err in errs[:5]:
                        lines.append(f"  - {err}")
                if summary_data.get("has_more"):
                    lines.append(
                        f"More matching events remain beyond max_events={max_events}; call delete_calendar_events_matching again to finish."
                    )
                return "\n".join(lines)

            elif action == 'create_calendar_events_batch':
                from datetime import datetime
                from pathlib import Path

                raw_events = _normalize_calendar_events_raw(params)
                from_file = False
                events_file = str(params.get("events_file") or params.get("file_path") or "").strip()
                if (not raw_events or not isinstance(raw_events, list)) and events_file:
                    ef_path = Path(events_file).expanduser()
                    if not ef_path.is_file():
                        return f"Error: events_file not found: {events_file}"
                    try:
                        loaded = json.loads(ef_path.read_text(encoding="utf-8"))
                    except Exception as exc:
                        return f"Error: could not parse JSON from events_file {events_file}: {exc}"
                    if isinstance(loaded, dict) and isinstance(loaded.get("events"), list):
                        loaded = loaded["events"]
                    if isinstance(loaded, list) and loaded and all(isinstance(x, list) for x in loaded):
                        loaded = [ev for chunk in loaded for ev in chunk]
                    raw_events = loaded
                    from_file = True

                if not raw_events or not isinstance(raw_events, list):
                    return (
                        "Error: No event list received. Pass a non-empty JSON array as top-level \"events\" "
                        "(sibling of \"action\"), params.events, or params.events_file (path to a JSON file "
                        "written by execute_code). Each object needs summary, start_time, end_time (ISO strings)."
                    )
                max_batch = 2000 if from_file else 500
                if len(raw_events) > max_batch:
                    return f"Error: at most {max_batch} events per batch; got {len(raw_events)}. Split into multiple calls."

                parsed: list[dict] = []
                parse_errors: list[str] = []

                def _parse_iso(s: Any) -> datetime | None:
                    if s is None:
                        return None
                    if isinstance(s, datetime):
                        return s
                    if not isinstance(s, str):
                        return None
                    t = s.strip()
                    if t.endswith("Z"):
                        t = t[:-1] + "+00:00"
                    try:
                        return datetime.fromisoformat(t)
                    except (ValueError, TypeError):
                        return None

                for idx, ev in enumerate(raw_events):
                    if not isinstance(ev, dict):
                        parse_errors.append(f"[{idx}] not an object")
                        continue
                    summary = ev.get("summary")
                    st = _parse_iso(ev.get("start_time"))
                    et = _parse_iso(ev.get("end_time"))
                    if not summary or st is None or et is None:
                        parse_errors.append(
                            f"[{idx}] need summary and valid ISO start_time/end_time; got summary={summary!r}"
                        )
                        continue
                    if et <= st:
                        parse_errors.append(f"[{idx}] end_time must be after start_time")
                        continue
                    raw_ev_rec = ev.get("recurrence") if "recurrence" in ev else ev.get("rrule")
                    raw_ev_rem = ev.get("reminders") if "reminders" in ev else ev.get("reminder_minutes")
                    try:
                        ev_rec = _normalize_calendar_recurrence(raw_ev_rec) if raw_ev_rec is not None else None
                        ev_rem = _normalize_calendar_reminders(raw_ev_rem) if raw_ev_rem is not None else None
                    except ValueError as exc:
                        parse_errors.append(f"[{idx}] {exc}")
                        continue
                    parsed.append(
                        {
                            "_batch_index": idx,
                            "summary": summary,
                            "start_time": st,
                            "end_time": et,
                            "description": ev.get("description"),
                            "location": ev.get("location"),
                            "time_zone": ev.get("time_zone"),
                            "recurrence": ev_rec,
                            "reminders": ev_rem,
                        }
                    )

                if parse_errors and not parsed:
                    return "Error: no valid events to create.\n" + "\n".join(parse_errors)

                rows: list[dict] = []
                for start_idx in range(0, len(parsed), 500):
                    chunk_rows = self.connector.create_calendar_events_batch(parsed[start_idx : start_idx + 500])
                    if chunk_rows:
                        rows.extend(chunk_rows)
                connector_error = str(getattr(self.connector, "last_error", "") or "").strip()
                if rows and not any(r.get("event_id") for r in rows) and connector_error:
                    return f"Error: {connector_error}"
                try:
                    from distr.core.agent.working_entity_ledger import record_entities

                    by_idx = {p["_batch_index"]: p for p in parsed}
                    created_items = [
                        {
                            "event_id": r["event_id"],
                            "summary": r.get("summary") or "",
                            "start_time": by_idx.get(r.get("index"), {}).get("start_time"),
                            "end_time": by_idx.get(r.get("index"), {}).get("end_time"),
                        }
                        for r in rows
                        if r.get("event_id")
                    ]
                    if created_items:
                        record_entities(
                            params.get("chat_id"),
                            provider="google_calendar",
                            entity_type="calendar_event",
                            items=created_items,
                            action="create",
                        )
                except Exception:
                    pass
                ok = sum(1 for r in rows if r.get("event_id"))
                requested = len(raw_events)
                fail = max(len(rows) - ok, requested - ok, len(parse_errors))
                lines = []
                if ok < requested:
                    lines.append(f"PARTIAL: created {ok} of {requested} requested event(s).")
                lines.append(
                    f"Batch calendar: created {ok} event(s), failed {fail}, input rows {requested}."
                )
                if parse_errors:
                    lines.append("Skipped invalid input rows:")
                    lines.extend(parse_errors[:10])
                ok_shown = 0
                ok_limit = 10 if len(rows) > 25 else len(rows)
                for r in rows:
                    sid = r.get("summary") or ""
                    if r.get("event_id"):
                        if ok_shown < ok_limit:
                            lines.append(f"  [{r['index']}] OK id={r['event_id']} — {sid[:80]}")
                            ok_shown += 1
                    else:
                        lines.append(
                            f"  [{r['index']}] FAILED — {sid[:80]} — {r.get('error', 'unknown')}"
                        )
                if ok > ok_shown:
                    lines.append(f"  ... and {ok - ok_shown} more created event(s).")
                return "\n".join(lines)

            elif action == 'get_calendar_event':
                event_id = str(params.get('event_id') or '').strip()
                if not event_id:
                    return "Error: event_id is required to get a calendar event"
                event = self.connector.get_calendar_event(event_id)
                if not event:
                    connector_error = str(getattr(self.connector, "last_error", "") or "").strip()
                    return f"Error: {connector_error or f'Calendar event not found (ID: {event_id})'}"
                return self._format_calendar_event(event, include_status=True)

            elif action == 'list_calendars':
                calendars = self.connector.list_calendars()
                if not calendars and self.connector.last_error:
                    return f"Error: {self.connector.last_error}"
                if not calendars:
                    return "No Google Calendars found."
                lines = [f"Found {len(calendars)} Google Calendar(s):"]
                for cal in calendars:
                    primary_tag = " [primary]" if cal.get("primary") else ""
                    lines.append(
                        f"- {cal.get('summary', 'Untitled')}{primary_tag} | ID: {cal.get('id', '')} | Role: {cal.get('accessRole', '')}"
                    )
                return "\n".join(lines)

            elif action == 'get_calendar_events':
                from datetime import datetime
                time_min_str = params.get('time_min')
                time_max_str = params.get('time_max')
                max_results = params.get('max_results', 10)
                query = params.get('query') or params.get('q')
                summary_contains = params.get('summary_contains')
                summary_prefix = params.get('summary_prefix')
                raw_compact = params.get('compact')
                
                time_min = None
                time_max = None
                
                if time_min_str:
                    try:
                        time_min = datetime.fromisoformat(str(time_min_str).replace("Z", "+00:00"))
                    except (ValueError, TypeError):
                        return "Error: Invalid time_min format"
                
                if time_max_str:
                    try:
                        time_max = datetime.fromisoformat(str(time_max_str).replace("Z", "+00:00"))
                    except (ValueError, TypeError):
                        return "Error: Invalid time_max format"
                
                raw_single_events = params.get('single_events', True)
                if isinstance(raw_single_events, str):
                    single_events = raw_single_events.strip().lower() not in ('false', '0', 'no')
                else:
                    single_events = bool(raw_single_events)

                get_kwargs: Dict[str, Any] = {}
                if not single_events:
                    get_kwargs['single_events'] = False
                if query and str(query).strip():
                    get_kwargs['query'] = str(query).strip()
                if summary_contains and str(summary_contains).strip():
                    get_kwargs['summary_contains'] = str(summary_contains).strip()
                if summary_prefix and str(summary_prefix).strip():
                    get_kwargs['summary_prefix'] = str(summary_prefix).strip()

                events = self.connector.get_calendar_events(
                    time_min, time_max, max_results, **get_kwargs
                )
                if events is None:
                    return "Error: Could not retrieve calendar events. Please ensure Google Calendar API is enabled in Google Cloud Console at https://console.cloud.google.com/apis/library/calendar-json.googleapis.com"
                if not events:
                    return "No events found."

                if raw_compact is None:
                    use_compact = len(events) > 25
                elif isinstance(raw_compact, str):
                    use_compact = raw_compact.strip().lower() in ('true', '1', 'yes')
                else:
                    use_compact = bool(raw_compact)

                if not use_compact:
                    result = f"Found {len(events)} event(s):\n\n"
                    for event in events:
                        result += self._format_calendar_event(event) + "\n"
                    return result

                def _compact_line(ev: Dict[str, Any]) -> str:
                    start_obj = ev.get('start') or {}
                    start_s = start_obj.get('dateTime', start_obj.get('date', ''))
                    return f"- {start_s} | {ev.get('summary', 'No Title')} | id={ev.get('id', '')}"

                starts = [
                    (ev.get('start') or {}).get('dateTime') or (ev.get('start') or {}).get('date') or ''
                    for ev in events
                ]
                starts = [s for s in starts if s]
                span = f" ({min(starts)} to {max(starts)})" if starts else ""
                lines = [f"Found {len(events)} event(s){span}:"]
                if len(events) <= 50:
                    lines.extend(_compact_line(ev) for ev in events)
                else:
                    lines.extend(_compact_line(ev) for ev in events[:25])
                    lines.append(f"... ({len(events) - 35} more events omitted) ...")
                    lines.extend(_compact_line(ev) for ev in events[-10:])
                    lines.append(
                        "Tip: To delete many matching events without listing every ID, use "
                        "action='delete_calendar_events_matching' with summary_prefix, summary_contains, or query "
                        "(and optional dry_run=true to preview)."
                    )
                return "\n".join(lines)
            
            elif action == 'get_schedule_tomorrow':
                events = self.connector.get_schedule_tomorrow()
                if not events:
                    return "No events scheduled for tomorrow."
                
                result = f"Tomorrow's schedule ({len(events)} event(s)):\n\n"
                for event in events:
                    result += self._format_calendar_event(event) + "\n"
                return result
            
            elif action == 'get_schedule_this_week':
                events = self.connector.get_schedule_this_week()
                if events is None:
                    return "Error: Could not retrieve schedule. Please ensure Google Calendar API is enabled in Google Cloud Console at https://console.cloud.google.com/apis/library/calendar-json.googleapis.com"
                if not events:
                    return "No events scheduled for this week."
                
                result = f"This week's schedule ({len(events)} event(s)):\n\n"
                for event in events:
                    result += self._format_calendar_event(event) + "\n"
                return result
            
            # Google Docs actions
            elif action == 'create_doc_from_markdown':
                title = params.get('title')
                markdown_content = params.get('markdown_content')
                folder_id = params.get('folder_id', 'root')
                
                if not title or not markdown_content:
                    return "Error: title and markdown_content are required"
                
                doc_id = self.connector.create_doc_from_markdown(title, markdown_content, folder_id)
                if not doc_id:
                    connector_error = str(getattr(self.connector, "last_error", "") or "").strip()
                    return f"Error: {connector_error or 'Failed to create document'}"
                doc_url = self.connector.get_document_url(doc_id)
                return f"Document created successfully (ID: {doc_id}; URL: {doc_url})"
            
            else:
                return f"Error: Unknown action '{action}'. Available actions: connection_status, check_inbox, find_and_read_email, read_email, get_email, get_email_thread, gmail_to_ticket, send_email, draft_email, list_drafts, get_draft, list_emails_by_type, reply_email, delete_email, trash_emails, mark_as_spam, archive_email, mark_as_read, spam_summary, download_email_attachment, download_email_attachments, list_drive_folders, list_drive_files, read_drive_file, upload_to_drive, read_pdf, list_calendars, create_calendar_event, update_calendar_event, delete_calendar_event, delete_calendar_events_batch, delete_calendar_events_matching, create_calendar_events_batch, get_calendar_event, get_calendar_events, get_schedule_tomorrow, get_schedule_this_week, create_doc_from_markdown"
        
        except Exception as e:
            logger.error(f"Error executing Google Workspace action: {e}", exc_info=True)
            return f"Error: {str(e)}"
    
    async def _arun(
        self,
        action: Optional[str] = None,
        params: Optional[Dict[str, Any]] = None,
        events: Optional[Any] = None,
        event_ids: Optional[Any] = None,
        **kwargs,
    ) -> str:
        """Async run method"""
        self._ensure_initialized()
        return self._run(action, params, events, event_ids, **kwargs)

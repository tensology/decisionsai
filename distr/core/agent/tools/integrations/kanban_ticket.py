"""
Ticket Board Tool — create, list, and manage tickets on Ticket Boards.

Replaces the old CreateCursorTicketTool. Works with the database-backed
KanbanBoard / KanbanLane / KanbanTicket models and supports attaching files
(images, documents, etc.) that were received in the conversation thread
(e.g. from Telegram).
"""
import html
import json
import logging
import os
import re
import shutil
import unicodedata
import webbrowser
from difflib import SequenceMatcher
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from distr.core.agent.tool_voice_format import voice_then_reference
from distr.core.db.orm_compat import orm_get_by_id
from distr.core.integrations.whatsapp.paths import resolve_whatsapp_media_disk_path
from distr.core.kanban.ticket_policy import (
    infer_ticket_complexity,
    normalize_source_provider,
    normalize_ticket_complexity,
    resolve_ticket_complexity,
)
from distr.core.kanban.lifecycle import DELIVERY_LANES, ensure_delivery_lanes
from langchain.tools import BaseTool
from pydantic import BaseModel, Field

from distr.core.agent.ticket_intent import (
    draft_ticket_from_request,
    format_skill_recommendations_markdown,
    is_weak_ticket_title,
    recommend_skills_for_ticket,
)


logger = logging.getLogger(__name__)

# Models often split move_ticket into two calls (ticket_id in one, lane_name in
# the other) and then hit the tool-round cap. Parse "move #345 to QA" from free
# text and require both fields in the same call, with a clear error if either
# is still missing.
_MOVE_TICKET_TEXT_RE = re.compile(
    r"(?i)\bmove\s+(?:ticket\s+)?#?\s*(?P<id>\d+)\s+"
    r"(?:from\s+.+?\s+)?(?:to|into|onto)\s+(?P<lane>[^.,;]+)"
)
# Marks a send_to_cli reply that was held for the proposal card instead of starting.
AWAITING_APPROVAL_MARK = "[Awaiting approval]"

_LANE_ALIASES = {
    "qa": "QA",
    "quality": "QA",
    "quality assurance": "QA",
    "in progress": "In Progress",
    "in-progress": "In Progress",
    "inprogress": "In Progress",
    "doing": "In Progress",
    "wip": "In Progress",
    "current": "In Progress",
    "backlog": "Backlog",
    "todo": "Backlog",
    "to-do": "Backlog",
    "to do": "Backlog",
}


def parse_move_ticket_instruction(text: str = "", ticket_id: int = 0, lane_name: str = "") -> tuple[int, str]:
    """Return (ticket_id, lane_name), filling gaps from 'move #N to Lane' text."""
    tid = int(ticket_id or 0)
    lane = str(lane_name or "").strip()
    raw = str(text or "").strip()
    if raw and (not tid or not lane):
        match = _MOVE_TICKET_TEXT_RE.search(raw)
        if match:
            if not tid:
                tid = int(match.group("id"))
            if not lane:
                lane = str(match.group("lane") or "").strip().rstrip(".,;: ")
    return tid, lane


def missing_move_ticket_params_error(ticket_id: int = 0, lane_name: str = "", text: str = "") -> str:
    """Actionable error that names both required parameters."""
    tid = int(ticket_id or 0) or "(missing)"
    lane = str(lane_name or "").strip() or "(missing)"
    message = (
        "move_ticket needs both ticket_id and lane_name in the same call. "
        "Example: action='move_ticket', ticket_id=345, lane_name='QA'. "
        "You can also put 'move #345 to QA' in the text field. "
        f"You sent ticket_id={tid} and lane_name={lane}."
    )
    return voice_then_reference(
        "I need the ticket number and the lane together to move that.",
        message,
    )


def _human_acceptance_required() -> str:
    return voice_then_reference(
        "That ticket is ready for your acceptance in QA.",
        "Only you can move a QA ticket to Complete. Open the board and make the final move there.",
    )


def resolve_lane_on_board(session, board_id: int, lane_name: str):
    """Match a lane by exact name, alias, or fuzzy / case-insensitive contains."""
    from distr.core.db.kanban import KanbanLane

    wanted = str(lane_name or "").strip()
    if not wanted:
        return None
    lanes = (
        session.query(KanbanLane)
        .filter_by(board_id=int(board_id))
        .order_by(KanbanLane.position, KanbanLane.id)
        .all()
    )
    if not lanes:
        return None
    lowered = wanted.lower()
    alias = _LANE_ALIASES.get(lowered, wanted)
    alias_lower = str(alias).lower()
    for candidate in dict.fromkeys((lowered, alias_lower)):
        for lane in lanes:
            if str(lane.name or "").strip().lower() == candidate:
                return lane
    # Prefer a longer, unambiguous contains match over a 1-2 letter wildcard.
    contains = [
        lane for lane in lanes
        if alias_lower and alias_lower in str(lane.name or "").lower()
    ]
    if len(contains) == 1:
        return contains[0]
    if contains:
        # Prefer the shortest name that still contains the query (QA over QAT).
        contains.sort(key=lambda lane: len(str(lane.name or "")))
        return contains[0]
    scored = []
    for lane in lanes:
        ratio = SequenceMatcher(None, alias_lower, str(lane.name or "").strip().lower()).ratio()
        scored.append((ratio, lane))
    scored.sort(key=lambda item: item[0], reverse=True)
    if scored and scored[0][0] >= 0.72:
        return scored[0][1]
    return None


WHATSAPP_WORK_KEYWORDS = {
    "asap",
    "board",
    "brief",
    "bug",
    "build",
    "client",
    "contract",
    "customer",
    "deadline",
    "deploy",
    "design",
    "fix",
    "invoice",
    "issue",
    "meeting",
    "project",
    "proposal",
    "quote",
    "review",
    "server",
    "task",
    "ticket",
    "urgent",
    "website",
    "workflow",
}


def _yaml_scalar(s: str) -> str:
    """YAML front-matter safe string (JSON double-quoted string is valid YAML 1.2)."""
    return json.dumps(s if s is not None else "", ensure_ascii=False)


def _plain_desc_for_ticket_export(raw: str) -> str:
    """Match web send-to-project: strip HTML-ish ticket descriptions for .tickets markdown."""
    if not raw:
        return "(no description)"
    if "<" not in raw:
        return (raw.strip() or "(no description)")
    t = re.sub(r"(?i)<br\s*/?>", "\n", raw)
    t = re.sub(r"</p\s*>", "\n\n", t)
    t = re.sub(r"</(h[1-6]|div|li|tr)\s*>", "\n", t)
    t = re.sub(r"<[^>]+>", "", t)
    return (html.unescape(t).strip() or "(no description)")


def _append_recommended_skills(title: str, description: str, text: str = "") -> tuple[str, list]:
    recommendations = recommend_skills_for_ticket(f"{title}\n\n{description}\n\n{text}")
    skills_markdown = format_skill_recommendations_markdown(recommendations)
    if skills_markdown and "## Recommended Skills" not in (description or ""):
        description = (description or "").strip()
        description = f"{description}\n\n{skills_markdown}".strip()
    return description, recommendations


def _read_yaml_frontmatter_field(path: str, field: str) -> Optional[str]:
    """Return a simple `field: value` from YAML front matter (first --- block only)."""
    try:
        with open(path, encoding="utf-8") as fh:
            in_fm = False
            for line in fh:
                stripped = line.strip()
                if stripped == "---":
                    if not in_fm:
                        in_fm = True
                        continue
                    break
                if not in_fm:
                    continue
                if stripped.startswith(f"{field}:"):
                    return stripped.split(":", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return None


def _find_existing_export_for_ticket(tickets_folder: str, kanban_ticket_id: int) -> Optional[str]:
    """Find an existing `.tickets/**/*.md` export for this Kanban ticket (updates in place)."""
    needle = f"source: kanban_ticket_{kanban_ticket_id}"
    matches: list[tuple[float, str]] = []
    try:
        for root, _, files in os.walk(tickets_folder):
            for name in files:
                if not name.endswith(".md"):
                    continue
                full = os.path.join(root, name)
                if not os.path.isfile(full):
                    continue
                try:
                    with open(full, encoding="utf-8") as fh:
                        head = fh.read(8000)
                    if needle not in head:
                        continue
                    matches.append((os.path.getmtime(full), full))
                except OSError:
                    continue
    except OSError:
        return None
    if not matches:
        return None
    matches.sort(key=lambda x: x[0])
    return matches[-1][1]


def _sanitize_ticket_title(title: str) -> str:
    """Keep Kanban titles short and avoid raw instruction dumps."""
    t = (title or "").strip()
    if not t:
        return t
    tl = t.lower()
    junk_markers = (
        "deliverables:", "requirements:", "also review", "reproduce steps",
        "## ", "```",
    )
    if any(m in tl for m in junk_markers) or "\n" in t or len(t) > 140:
        parts = re.split(r"[.!?]\s+", t)
        first = parts[0].strip() if parts else t
        if len(first) >= 8:
            t = first[:120]
        else:
            t = t.split("\n")[0].strip()[:120]
    meta_prefixes = ("investigate and fix ", "create a ticket", "user wants ", "the user ")
    for p in meta_prefixes:
        if tl.startswith(p):
            t = t[len(p) :].strip()
            tl = t.lower()
            break
    return t[:200]


class TicketDraftInput(BaseModel):
    """One independently executable item in an atomic ticket batch."""

    title: str = Field(description="Concrete, outcome-oriented ticket title")
    description: str = Field(description="Self-contained scope, constraints, acceptance criteria, and validation")
    priority: str = Field(default="medium", description="Priority: low, medium, high, critical")
    complexity: str = Field(default="auto", description="Complexity: auto, low, medium, high")
    parent_ticket_id: int = Field(default=0, description="Optional parent ticket ID")


class KanbanTicketInput(BaseModel):
    """Input schema for KanbanTicketTool."""
    text: str = Field(default="", description="Free-form instruction text (the tool parses board/lane/title from it)")
    action: str = Field(default="create_ticket", description="Action: list_boards, get_active_board, open_board, create_board, update_board, delete_board, create_ticket, create_ticket_batch, list_tickets, list_trello_tickets, list_jira_tickets, get_ticket, discuss_ticket, update_ticket, move_ticket, delete_ticket, merge_ticket, attach_file, add_todo, toggle_todo, add_link, send_to_project, send_to_cli, update_external_ticket, move_external_ticket, comment_external_ticket, activate_board, workflow_overview, whatsapp_sync, whatsapp_latest_activity, whatsapp_work_overview, whatsapp_project_feed, whatsapp_list_contacts, whatsapp_list_chats, whatsapp_list_messages, whatsapp_mark_processed, whatsapp_snapshot_to_ticket, whatsapp_project_snapshot_to_ticket, whatsapp_send_message, whatsapp_set_draft, whatsapp_get_draft, whatsapp_list_drafts")
    board_name: str = Field(default="", description="Board name (fuzzy matched)")
    board_id: int = Field(default=0, description="Board ID (exact)")
    target_board_name: str = Field(default="", description="Destination board name for move_ticket when moving a ticket across boards")
    target_board_id: int = Field(default=0, description="Destination board ID for move_ticket when moving a ticket across boards")
    lane_name: str = Field(default="", description="Lane to move a ticket into (fuzzy matched: QA, In Progress, Backlog, Current). For move_ticket this is required in the SAME call as ticket_id. Do not send lane_name in a follow-up call on its own.")
    move_reason: str = Field(default="", max_length=120, description="Reason for moving a ticket, recorded in lane history.")
    title: str = Field(default="", description="Ticket title")
    description: str = Field(default="", description="Ticket description")
    tickets: List[TicketDraftInput] = Field(default_factory=list, description="For create_ticket_batch: 1-25 complete ticket drafts, created atomically in the supplied order")
    skip_existing_titles: bool = Field(default=True, description="For create_ticket_batch: skip titles already on the board to make retries idempotent")
    priority: str = Field(default="medium", description="Priority: low, medium, high, critical")
    complexity: str = Field(default="auto", description="Ticket complexity: auto, low, medium, high. Auto lets the orchestrator assess complexity; low/medium/high are manual overrides.")
    ticket_id: int = Field(default=0, description="Ticket ID for get/update/move/delete/discuss. For move_ticket, pass ticket_id AND lane_name together in one call (or put 'move #123 to QA' in text).")
    keep_id: int = Field(default=0, description="Ticket ID to keep for merge_ticket (surviving ticket)")
    duplicate_id: int = Field(default=0, description="Ticket ID to archive for merge_ticket (merged into keep_id)")
    allow_cross_project: bool = Field(default=False, description="For merge_ticket: allow merging tickets that belong to different projects")
    external_issue_key: str = Field(
        default="",
        description=(
            "Jira-style issue key (e.g. PROJ-42) for discuss_ticket when only the external key is known; "
            "matches a local board ticket's external_id. Do not use for keys that only exist on Jira when the user "
            "message already includes '[Ticket Board — discuss this ticket]' — context is already in-thread."
        ),
    )
    external_item_id: str = Field(default="", description="Remote Trello card ID or Jira issue key for external ticket update/move/comment actions")
    comment_text: str = Field(default="", description="Comment body for comment_external_ticket")
    file_path: str = Field(default="", description="File path for attach_file action")
    url: str = Field(default="", description="URL for add_link action")
    todo_text: str = Field(default="", description="Text for add_todo/toggle_todo action")
    linked_project_id: int = Field(default=0, description="Link ticket to a project by ID")
    project_id: int = Field(default=0, description="Project ID for project-scoped WhatsApp feed/snapshot actions")
    project_name: str = Field(default="", description="Project name for project-scoped WhatsApp feed/snapshot actions")
    linked_workflow_id: int = Field(default=0, description="Link ticket to a workflow by ID")
    send_to_cli: bool = Field(default=False, description="If True, send ticket directly to project CLI instead of running a workflow")
    jid_phone: str = Field(default="", description="WhatsApp chat phone/group key")
    jid: str = Field(default="", description="WhatsApp full JID")
    message_ids: List[int] = Field(default_factory=list, description="WhatsApp message IDs for read/snapshot actions")
    message_limit: int = Field(default=50, description="Limit for WhatsApp list actions")
    unprocessed_only: bool = Field(default=False, description="Filter only unprocessed WhatsApp messages")
    source_provider: str = Field(default="", description="Origin provider for the ticket: whatsapp, gmail, telegram, jira, trello, web, manual")
    source_external_id: str = Field(default="", description="Provider-specific message/card/issue ID")
    source_thread_id: str = Field(default="", description="Provider-specific thread/chat ID")
    source_contact: str = Field(default="", description="Contact/sender/channel name for the source")
    source_url: str = Field(default="", description="URL back to the source item when available")
    source_label: str = Field(default="", description="Human label for the source shown in ticket UI")


class KanbanTicketTool(BaseTool):
    """Create and manage tickets on Ticket Boards.

    ACTIONS (pass as the 'action' parameter):
      list_boards        — list all boards
      get_active_board   — show which board is currently active/in use
      open_board         — open the Ticket Board UI in the browser (optional board_name, board_id, source_provider)
      create_board       — create a new board (requires board_name)
      update_board       — edit a board name, description, or default project (board id/name; title is the new name)
      delete_board       — delete a board (requires board_id or board_name)
      list_lanes         — list lanes for a board (requires board_id or board_name)
      create_ticket      — create a ticket (requires board_name or board_id, plus title)
      create_ticket_batch — atomically create 1-25 scoped tickets; prefer this for three or more work items
      list_tickets       — list tickets in a board or lane
      get_ticket         — get ticket details (requires ticket_id)
      discuss_ticket     — load ticket into context for Q&A (ticket_id, external_issue_key, or recent #id / issue key in text); use when user wants to talk through a ticket without sending to project yet
      update_ticket      — update a ticket (requires ticket_id)
      move_ticket        — move a ticket to a different lane or board. Always pass ticket_id AND lane_name in the SAME call (example: ticket_id=345, lane_name='QA'). You may also put 'move #345 to QA' in text. Do not split ticket_id and lane_name across two calls.
      update_external_ticket  — update a remote Trello/Jira item (requires external_item_id or external_issue_key)
      move_external_ticket    — move a remote Trello/Jira item (requires external_item_id or external_issue_key and lane_name/status)
      comment_external_ticket — add a comment to a remote Trello/Jira item
      delete_ticket      — delete a ticket (requires ticket_id)
      merge_ticket      — merge a duplicate into a kept ticket (requires keep_id, duplicate_id); archives the duplicate, does not delete it
      attach_file        — attach a local file to a ticket (requires ticket_id, file_path)
      delete_file        — remove an attached file (requires ticket_id, file_path as filename)
      add_todo           — add a checklist item (requires ticket_id, text)
      toggle_todo        — toggle a checklist item done/undone (requires ticket_id, todo_text)
      delete_todo        — remove a checklist item (requires ticket_id, todo_text)
      add_link           — add a URL link (requires ticket_id, title, url)
      delete_link        — remove a link (requires ticket_id, url)
      send_to_project    — send ticket to linked project's .tickets folder (requires ticket_id)
      workflow_overview         — show active workflow/backend runs
      whatsapp_sync             — pull stored WhatsApp relay messages into the local app database
      whatsapp_latest_activity  — show who last messaged on WhatsApp and recent chat activity
      whatsapp_work_overview    — summarize recent WhatsApp messages that look work-related
      whatsapp_project_feed     — preview unticketed WhatsApp messages for a project or linked board
      whatsapp_list_contacts    — list contacts or senders with inbound WhatsApp messages
      whatsapp_list_chats       — list WhatsApp chats available to the agent
      whatsapp_list_messages    — read latest WhatsApp messages for a chat
      whatsapp_mark_processed   — mark WhatsApp messages/chat as handled or unhandled
      whatsapp_snapshot_to_ticket — create a ticket snapshot from WhatsApp messages
      whatsapp_project_snapshot_to_ticket — create a backlog ticket from a project or board WhatsApp feed
      whatsapp_send_message     — send a WhatsApp message to a chat/group
      whatsapp_set_draft        — leave a reply draft in WhatsApp for user review (does not send)
      whatsapp_get_draft        — read the saved reply draft for a chat or board-linked WhatsApp
      whatsapp_list_drafts      — list chats with outstanding reply drafts awaiting review

    REQUIRED PARAMETERS:
      action  — one of the actions above
      text    — free-form instruction (the tool will parse board/lane/title from it)

    OPTIONAL PARAMETERS:
      board_name   — board name (fuzzy matched)
      board_id     — board ID (exact)
      target_board_name — destination board name for cross-board ticket moves
      target_board_id   — destination board ID for cross-board ticket moves
      lane_name    — lane name (fuzzy matched, defaults to first lane / "Backlog")
      title        — ticket title
      description  — ticket description
      priority     — low / medium / high / critical
      ticket_id    — ticket ID for get/update/attach/todo/link/discuss actions
      keep_id      — surviving ticket ID for merge_ticket
      duplicate_id — ticket ID to archive for merge_ticket
      allow_cross_project — allow merge_ticket across different projects (default false)
      external_issue_key — Jira key for discuss_ticket when the local numeric id is unknown
      external_item_id — Trello card ID or Jira issue key for remote update/move/comment actions
      comment_text — comment body for remote comments
      file_path    — local file path for attach_file action
      url          — URL for add_link action
      todo_text    — text for add_todo action
      jid_phone    — WhatsApp phone/group key for WhatsApp actions
      jid          — explicit WhatsApp JID for WhatsApp send action
      message_ids  — message IDs used by WhatsApp snapshot action
      message_limit — fetch limit for WhatsApp list actions

    CONVERSATION CONTEXT:
      When creating a ticket, the tool automatically gathers the recent conversation
      thread (including references to files/images received from Telegram) and uses
      it to build a rich ticket description. If images or documents were mentioned
      or received in the thread, they are attached to the ticket automatically.
    """

    name: str = "create_ticket"
    args_schema: type[BaseModel] = KanbanTicketInput
    description: str = (
        "Full CRUD for Ticket boards and tickets. "
        "Use action='create_ticket' with board_name and title to create a ticket. "
        "For three or more work items, prefer action='create_ticket_batch' with complete tickets; it creates them "
        "atomically, returns every concrete ID, and skips matching existing titles on retries. "
        "Do not use this tool when the user asks to type ticket text into the active app; use type_text instead. "
        "Do not use this tool when the user asks to create/write a ticket in a folder such as Downloads, Desktop, "
        "Documents, or a filesystem path; use file_operations to create a file there instead. "
        "Use create_cursor_ticket only for explicit Cursor handoff requests. "
        "When the user asks for a Trello card or Jira ticket, still use action='create_ticket'; "
        "the tool will create it on the matching remote board instead of the local Kanban database. "
        "Use action='list_boards' to see available boards (local, Trello, and Jira). "
        "Use action='open_board' when the user asks to open the ticket board or a specific board "
        "(local, Jira, or Trello). Pass board_name and optional source_provider ('local', 'jira', 'trello'). "
        "Do not guess browser URLs or use smart_open for ticket boards — this action opens the correct "
        "DecisionsAI /tickets/ deep link. "
        "Use action='get_active_board' to see the active local board in use. "
        "Use action='list_trello_tickets' or action='list_jira_tickets' with board_name to read external board tickets. "
        "Use action='discuss_ticket' when the user wants to talk through a **local** ticket (numeric id or row copied to "
        "the board with external_id). Skip discuss_ticket with external_issue_key if the user message already starts "
        "with '[Ticket Board — discuss this ticket]' from the UI — that message is the source of truth for external "
        "Jira/Trello cards that were not copied to a local row. "
        "Also use discuss_ticket when the user says 'let's talk about this ticket' without that banner — pass ticket_id, "
        "external_issue_key, or text with #id / Jira key. "
        "Use action='create_board' with board_name to create a new board. "
        "Use action='activate_board' with board_name to set a board as the active/default board. "
        "Use action='delete_ticket' with ticket_id to delete a ticket. "
        "Use action='merge_ticket' with keep_id and duplicate_id to copy the duplicate's notes, links, "
        "attachments and comments into the kept ticket, re-point references, and archive the duplicate "
        "(not hard-delete). Different projects require allow_cross_project=true. "
        "Use action='move_ticket' with ticket_id AND lane_name in the SAME call to move a ticket within the current board. Never split those two fields across calls. "
        "For a ticket that belongs on another board, use action='move_ticket' with ticket_id plus target_board_name "
        "or target_board_id; include lane_name only when the user named a specific destination lane. "
        "Use action='update_external_ticket', 'move_external_ticket', or 'comment_external_ticket' for follow-up changes "
        "to Trello/Jira items; pass external_item_id or external_issue_key plus provider context in text/board_name. "
        "Use action='attach_file' with ticket_id and file_path to attach files. "
        "Use action='send_to_project' with ticket_id to send ticket to the linked project folder. "
        "Use action='send_to_cli' with ticket_id to send ticket to pi coding agent for execution. "
        "Use action='approve_proposal' or 'decline_proposal' (ticket_id optional when only one is waiting) when the owner says approve or decline to a proposal or approval you told him about. "
        "Use action='workflow_overview' to get active workflow/backend run phases. "
        "Use action='whatsapp_sync' when the user asks to sync or refresh WhatsApp messages from the relay. "
        "Use action='whatsapp_latest_activity' when the user asks who messaged last, whether any WhatsApp messages came in, or for the latest WhatsApp activity. "
        "Use action='whatsapp_work_overview' when the user asks what WhatsApp messages look work-related or need ticketing/follow-up. "
        "Use action='whatsapp_project_feed' when the user asks for a project or board's WhatsApp feed, for example "
        "'look at Storefront WhatsApp', 'fetch MobileApp WhatsApp messages', or 'what came in for X project'. "
        "That action previews unticketed linked messages and asks whether to create a snapshot ticket. "
        "Use action='whatsapp_list_contacts' when the user asks which contacts have messaged, who messages are coming from, or for WhatsApp contacts/senders. "
        "Use action='whatsapp_list_chats' to list WhatsApp chats. "
        "Use action='whatsapp_list_messages' with jid_phone to read recent messages. "
        "Use action='whatsapp_mark_processed' with message_ids or jid_phone to mark WhatsApp messages handled/unhandled. "
        "Use action='whatsapp_snapshot_to_ticket' with board_name/board_id and jid_phone or message_ids to snapshot into a ticket. "
        "Use action='whatsapp_project_snapshot_to_ticket' only after the user confirms or explicitly says to create/snapshot the project WhatsApp feed. "
        "Use action='whatsapp_send_message' with jid or jid_phone plus text to reply in WhatsApp. "
        "Use action='whatsapp_set_draft' with text plus jid_phone or a board linked to WhatsApp to leave a draft "
        "for the user to review in the WhatsApp composer (does not send). "
        "Use action='whatsapp_get_draft' or whatsapp_list_drafts to see drafts waiting for user approval. "
        "The tool automatically gathers conversation context and attaches any "
        "images/documents from the chat thread to the ticket. "
        "IMPORTANT: When user says 'create a ticket', call this tool with "
        "action='create_ticket'. Pass the user's full instruction as 'text'. First check whether they meant a "
        "Kanban board ticket, a filesystem ticket file, a Cursor/project ticket, or typed-out text. "
        "BOARD SELECTION: When creating a ticket, if there are multiple boards "
        "and the user hasn't specified one, call action='list_boards' first and "
        "ASK the user which board to use. If there is only one board, use it "
        "automatically but ALWAYS tell the user which board the ticket was added to. "
        "ACTIVE BOARD: When user says 'I'm working on board X' or 'use board X', "
        "call action='activate_board' with board_name. After that, all ticket "
        "commands default to this board without needing to specify it again. "
        "LINKING: You can link a ticket to a project via linked_project_id or "
        "to a workflow via linked_workflow_id when creating or updating a ticket."
    )

    chat_manager: Any = Field(default=None, exclude=True)
    llm_service: Any = Field(default=None, exclude=True)
    event_queue: Any = Field(default=None, exclude=True)

    # Track last created ticket for follow-up commands
    _last_ticket_id: Optional[int] = None
    _last_board_id: Optional[int] = None

    def __init__(self, chat_manager=None, llm_service=None, event_queue=None, **kwargs):
        super().__init__(**kwargs)
        self.chat_manager = chat_manager
        self.llm_service = llm_service
        self.event_queue = event_queue

    def get_triggers(self) -> list[str]:
        return [
            "create a ticket", "create ticket", "make a ticket",
            "add a ticket", "new ticket", "add ticket",
            "create a ticket board ticket", "ticket board ticket",
            "add to board", "add to the board",
            "list boards", "show boards", "my boards",
            "open ticket board", "open the ticket board", "open kanban board",
            "open board", "show ticket board", "go to ticket board",
            "active board", "current board", "board in use", "in use board",
            "which board is active", "what is the active board",
            "list tickets", "show tickets",
            "move ticket to board", "move ticket from board",
            "move card to board", "move card from board",
            "transfer ticket to board", "relocate ticket to board",
            "whatsapp messages", "whatsapp context", "whatsapp thread",
            "list whatsapp messages", "show whatsapp messages",
            "whatsapp chats", "whatsapp contacts", "whatsapp sync",
            "whatsapp snapshot", "create ticket from whatsapp",
            "project whatsapp feed", "whatsapp feed", "snapshot whatsapp feed",
            "let's talk about this ticket", "lets talk about this ticket",
            "talk about this ticket", "discuss this ticket", "load this ticket",
            "let's discuss this ticket", "help me think through this ticket",
        ]

    # ── DB helpers ────────────────────────────────────────────────────────

    def _get_session(self):
        from distr.core.db import get_session
        return get_session()

    def _source_chat_id_for_new_ticket(self, *, project_id=None) -> Optional[int]:
        """Chat thread linked for lane-move notifications (board agent / Kanban UI)."""
        if not self.chat_manager:
            return None
        try:
            cid = self.chat_manager.get_current_chat()
            from distr.core.db import Chat
            from distr.core.workflow.development_threads import is_development_thread
            with self._get_session() as db:
                chat = db.get(Chat, int(cid)) if cid else None
                if chat is not None and is_development_thread(db, chat) and chat.project_id is not None and (project_id is None or chat.project_id == project_id):
                    return int(chat.id)
            return None
        except Exception:
            return None

    def _all_boards(self) -> List[Dict]:
        from distr.core.db.kanban import KanbanBoard
        with self._get_session() as s:
            boards = (
                s.query(KanbanBoard)
                .filter(
                    KanbanBoard.source == "database",
                    (KanbanBoard.archived == False) | (KanbanBoard.archived == None),
                )
                .order_by(KanbanBoard.name)
                .all()
            )
            return [self._board_dict(b) for b in boards]

    @staticmethod
    def _board_dict(board) -> Dict:
        source_lane = getattr(board, "agent_source_lane", None) or ""
        done_lane = getattr(board, "agent_done_lane", None) or ""
        if not (source_lane or done_lane):
            try:
                from distr.core.utils import load_settings_from_db

                settings = load_settings_from_db()
                source_lane = settings.get("kanban_agent_source_lane") or ""
                done_lane = settings.get("kanban_agent_done_lane") or ""
            except Exception:
                pass
        return {
            "id": board.id,
            "name": board.name,
            "description": board.description or "",
            "default_project_id": board.default_project_id,
            "default_workflow_id": board.default_workflow_id,
            "default_action_id": board.default_action_id,
            "send_to_cli": bool(board.send_to_cli),
            "agent_source_lane": source_lane,
            "agent_done_lane": done_lane,
        }

    def _find_board(self, board_id: Optional[int] = None, board_name: Optional[str] = None) -> Optional[Dict]:
        """Find an explicit board; only an unnamed request may use the active board."""
        from distr.core.db.kanban import KanbanBoard
        with self._get_session() as s:
            if board_id:
                b = orm_get_by_id(s, KanbanBoard, board_id)
                if b:
                    return self._board_dict(b)
                return None
            if board_name:
                name_lower = board_name.strip().lower()
                # Strip spaces/punctuation for loose comparison
                name_stripped = re.sub(r'[^a-z0-9]', '', name_lower)
                boards = (
                    s.query(KanbanBoard)
                    .filter(
                        KanbanBoard.source == "database",
                        (KanbanBoard.archived == False) | (KanbanBoard.archived == None),
                    )
                    .all()
                )
                # Exact match first
                for b in boards:
                    if b.name.lower() == name_lower:
                        return self._board_dict(b)
                for b in boards:
                    if name_stripped and name_stripped == re.sub(r'[^a-z0-9]', '', b.name.lower()):
                        return self._board_dict(b)
                # Fuzzy matching needs at least two shared words, never one generic word.
                name_words = set(name_lower.split())
                matches = [b for b in boards if len(name_words & set(b.name.lower().split())) >= 2]
                if len(matches) == 1:
                    return self._board_dict(matches[0])
            else:
                active_board, _was_recovered = self._get_active_board(auto_recover=True)
                if active_board:
                    return active_board
        return None

    def _get_active_board(self, auto_recover: bool = False) -> tuple[Optional[Dict], bool]:
        """Return active board and whether it was auto-recovered."""
        from distr.core.db.kanban import KanbanBoard
        with self._get_session() as s:
            active = (
                s.query(KanbanBoard)
                .filter(
                    KanbanBoard.in_use == True,
                    KanbanBoard.source == "database",
                    (KanbanBoard.archived == False) | (KanbanBoard.archived == None),
                )
                .order_by(KanbanBoard.modified_date.desc(), KanbanBoard.id.desc())
                .first()
            )
            if active:
                return (self._board_dict(active), False)

            boards = (
                s.query(KanbanBoard)
                .filter(
                    KanbanBoard.source == "database",
                    (KanbanBoard.archived == False) | (KanbanBoard.archived == None),
                )
                .order_by(KanbanBoard.modified_date.desc(), KanbanBoard.id.desc())
                .all()
            )
            if not boards:
                return (None, False)

            # Keep behavior deterministic for callers even when no active board exists.
            candidate = boards[0]
            if not auto_recover:
                return (self._board_dict(candidate), False)

            # Self-heal: activate the board and its project together so "in use"
            # queries from chat, work intake and the UI all agree.
            from distr.core.kanban.scope import set_active_board

            set_active_board(s, int(candidate.id))
            s.commit()
            return (self._board_dict(candidate), True)

    def _get_lanes(self, board_id: int) -> List[Dict]:
        from distr.core.db.kanban import KanbanLane
        with self._get_session() as s:
            lanes = s.query(KanbanLane).filter_by(board_id=board_id).order_by(KanbanLane.position).all()
            return [{"id": l.id, "name": l.name, "position": l.position} for l in lanes]

    def _find_lane(self, board_id: int, lane_name: Optional[str] = None) -> Optional[Dict]:
        lanes = self._get_lanes(board_id)
        if not lanes:
            return None
        if not lane_name:
            # Default to first lane (usually "Backlog")
            return lanes[0]
        name_lower = lane_name.strip().lower()
        for l in lanes:
            if l["name"].lower() == name_lower:
                return l
        for l in lanes:
            if name_lower in l["name"].lower() or l["name"].lower() in name_lower:
                return l
        return lanes[0]  # fallback to first

    # ── Conversation context ─────────────────────────────────────────────

    def _get_conversation_context(self, max_messages: int = 30) -> tuple[str, List[str]]:
        """Return (conversation_text, list_of_file_paths_mentioned).

        Scans recent messages for file paths (images/docs saved from Telegram)
        and builds a text summary of the conversation thread.
        """
        file_paths: List[str] = []
        conversation_lines: List[str] = []

        if not self.chat_manager:
            return "", file_paths

        try:
            current_chat_id = self.chat_manager.get_current_chat()
            if not current_chat_id:
                return "", file_paths

            history = self.chat_manager.get_chat_history(current_chat_id)
            recent = [m for m in history if m.get("role") in ("user", "assistant")][-max_messages:]

            # Regex to find file paths in messages
            path_re = re.compile(r'(?:/[^\s\]]+|~/[^\s\]]+)')
            telegram_file_re = re.compile(r'\[Telegram \w+ saved to ([^\]]+)\]')

            for msg in recent:
                role = msg.get("role", "unknown")
                content = (msg.get("content") or "").strip()
                if not content:
                    continue

                prefix = "User" if role == "user" else "Assistant"
                conversation_lines.append(f"{prefix}: {content}")

                # Extract file paths
                for m in telegram_file_re.finditer(content):
                    fp = m.group(1).strip()
                    if os.path.exists(fp):
                        file_paths.append(fp)
                for m in path_re.finditer(content):
                    fp = os.path.expanduser(m.group(0).strip())
                    if os.path.isfile(fp) and fp not in file_paths:
                        # Skip .tickets/ markdown files — those are project ticket
                        # artifacts, not user-provided attachments.
                        if '/.tickets/' in fp and fp.endswith('.md'):
                            continue
                        file_paths.append(fp)

        except Exception as e:
            logger.error("Error gathering conversation context: %s", e, exc_info=True)

        return "\n".join(conversation_lines), file_paths

    # ── File attachment ───────────────────────────────────────────────────

    def _attach_file_to_ticket(self, ticket_id: int, file_path: str) -> Optional[str]:
        """Copy file into kanban_uploads and create a KanbanTicketFile record."""
        from distr.core.db.kanban import KanbanTicketFile
        from distr.core.paths import DB_DIR

        if not os.path.isfile(file_path):
            return None

        upload_dir = os.path.join(DB_DIR, "kanban_uploads", str(ticket_id))
        os.makedirs(upload_dir, exist_ok=True)

        safe_name = os.path.basename(file_path)
        dest = os.path.join(upload_dir, safe_name)

        # Avoid overwriting — add timestamp if collision
        if os.path.exists(dest):
            stem, ext = os.path.splitext(safe_name)
            ts = datetime.now().strftime("%H%M%S")
            safe_name = f"{stem}_{ts}{ext}"
            dest = os.path.join(upload_dir, safe_name)

        shutil.copy2(file_path, dest)

        with self._get_session() as s:
            rec = KanbanTicketFile(ticket_id=ticket_id, filename=safe_name, file_path=dest)
            s.add(rec)
            s.flush()
            return safe_name

    # ── LLM-based ticket summarisation ────────────────────────────────────

    def _summarise_for_ticket(self, raw_text: str) -> Dict[str, str]:
        """Use the LLM to extract ticket(s) from raw text.

        If the text contains multiple distinct tasks/action items, returns
        multiple tickets. Otherwise returns a single ticket.

        Returns {"title": ..., "description": ...} for single mode,
        or a list of those dicts for bulk mode.
        """
        # Detect bulk mode
        is_bulk = self._detect_bulk_mode(raw_text)

        if is_bulk and self.llm_service and hasattr(self.llm_service, '_model_name'):
            try:
                prompt = (
                    "You are a project manager creating work tickets from meeting notes or a task list.\n"
                    "Extract ALL distinct tasks, action items, or work items from the text below.\n\n"
                    "For each item, provide:\n"
                    "- title: concise ticket title (max 10 words)\n"
                    "- description: actionable description of what needs to be done\n"
                    "- priority: low, medium, high, or critical\n\n"
                    "RULES:\n"
                    "- Each ticket should be a SEPARATE, independent work item\n"
                    "- Write descriptions as actionable tasks, not summaries\n"
                    "- Do NOT combine multiple tasks into one ticket\n"
                    "- Do NOT reference the meeting or conversation\n\n"
                    "Reply with a JSON array only (no markdown fences):\n"
                    '[{"title": "...", "description": "...", "priority": "medium"}, ...]\n\n'
                    f"Text:\n{raw_text[:4000]}"
                )
                result = self._call_llm_sync(prompt)
                if result:
                    import json as _json
                    # Strip markdown fences
                    cleaned = result.strip()
                    if cleaned.startswith("```"):
                        cleaned = re.sub(r'^```\w*\s*', '', cleaned)
                        cleaned = re.sub(r'\s*```\s*$', '', cleaned)
                    parsed = _json.loads(cleaned)
                    if isinstance(parsed, list) and len(parsed) > 1:
                        return parsed  # Return list for bulk mode
            except Exception as e:
                logger.warning("Bulk ticket extraction failed, falling back to single: %s", e)

        # Single ticket mode (original behavior)
        if self.llm_service and hasattr(self.llm_service, '_model_name'):
            try:
                prompt = (
                    "You are a project manager creating a work ticket. "
                    "Given the following conversation, extract:\n"
                    "1. A concise ticket title (max 10 words) — describe the ISSUE or TASK, not the act of creating a ticket.\n"
                    "2. A clear, actionable description written as a task — what needs to be done, investigated, or fixed.\n\n"
                    "RULES:\n"
                    "- Write the description as an actionable work item (e.g. 'Investigate why Iridium is rejecting emails...').\n"
                    "- Do NOT write 'Create a ticket about...' or 'The user wants...' — write the actual task.\n"
                    "- Do NOT reference the conversation or the user — just describe the work.\n"
                    "- Do NOT paste the user's full instruction into the title — summarize into a short headline.\n"
                    "- Do NOT put markdown headings, bullet lists, or section labels like Deliverables or Requirements in the title.\n"
                    "- If files or images are mentioned as relevant to the issue, note them.\n"
                    "- Do NOT reference .tickets/*.md files — those are internal artifacts.\n\n"
                    "Reply ONLY in this exact format:\n"
                    "Title: <title>\n"
                    "Description: <description>\n\n"
                    f"Conversation:\n{raw_text[:3000]}"
                )
                result = self._call_llm_sync(prompt)
                if result:
                    title_match = re.search(r'^Title:\s*(.+)', result, re.MULTILINE | re.IGNORECASE)
                    desc_match = re.search(r'^Description:\s*(.+)', result, re.MULTILINE | re.IGNORECASE | re.DOTALL)
                    title = title_match.group(1).strip() if title_match else ""
                    desc = desc_match.group(1).strip() if desc_match else result
                    if title and not is_weak_ticket_title(title):
                        title = _sanitize_ticket_title(title)
                        return {"title": title, "description": desc}
                    draft = draft_ticket_from_request(raw_text)
                    return {"title": draft.title, "description": draft.description}
            except Exception as e:
                logger.warning("LLM summarisation failed, using fallback: %s", e)

        # Fallback
        draft = draft_ticket_from_request(raw_text)
        return {"title": _sanitize_ticket_title(draft.title), "description": draft.description}

    def _detect_bulk_mode(self, text: str) -> bool:
        """Detect if text contains multiple distinct tasks/items."""
        if len(text) < 200:
            return False
        # Count bullet points, numbered items, action items
        lines = text.strip().split("\n")
        bullet_count = sum(1 for l in lines if re.match(r'^\s*[-•*]\s+', l))
        numbered_count = sum(1 for l in lines if re.match(r'^\s*\d+[.)]\s+', l))
        action_count = sum(1 for l in lines if re.match(r'^\s*(TODO|ACTION|TASK|ITEM)\s*:', l, re.IGNORECASE))
        return (bullet_count >= 3) or (numbered_count >= 3) or (action_count >= 2) or (len(text) > 1000)

    def _call_llm_sync(self, prompt: str) -> Optional[str]:
        """Synchronous LLM call for ticket summarisation."""
        try:
            import ollama
            model = getattr(self.llm_service, '_model_name', 'ornith:9b')
            resp = ollama.chat(model=model, messages=[
                {"role": "system", "content": "You are a concise project manager assistant."},
                {"role": "user", "content": prompt},
            ])
            return resp.get("message", {}).get("content", "")
        except Exception:
            pass
        try:
            from openai import OpenAI
            from distr.core.settings import load_settings_from_db
            settings = load_settings_from_db()
            api_key = settings.get("openai_key", "")
            if api_key:
                client = OpenAI(api_key=api_key)
                resp = client.chat.completions.create(
                    model="gpt-4o-mini",
                    messages=[
                        {"role": "system", "content": "You are a concise project manager assistant."},
                        {"role": "user", "content": prompt},
                    ],
                    max_tokens=500,
                )
                return resp.choices[0].message.content
        except Exception:
            pass
        return None

    def _load_connected_accounts(self) -> list[dict]:
        """Return configured third-party accounts in a consistent shape."""
        import json as _json
        from distr.core.settings import load_settings_from_db

        settings = load_settings_from_db()
        raw = settings.get("connected_accounts") or "[]"
        if isinstance(raw, str):
            try:
                accounts = _json.loads(raw)
            except Exception:
                return []
        else:
            accounts = raw if isinstance(raw, list) else []
        return [acct for acct in accounts if isinstance(acct, dict)]

    def _account_for_provider(self, provider: str) -> Optional[dict]:
        provider = (provider or "").lower().strip()
        for acct in self._load_connected_accounts():
            if (acct.get("provider") or "").lower() != provider:
                continue
            if acct.get("is_valid") is False:
                continue
            if provider == "trello" and acct.get("api_key") and acct.get("api_token"):
                return acct
            if provider == "jira" and acct.get("email") and acct.get("api_token"):
                return acct
        return None

    def _remote_provider_from_request(self, text: str, board_name: str = "") -> Optional[str]:
        haystack = f"{text or ''} {board_name or ''}".lower()
        if "trello" in haystack:
            return "trello"
        if "jira" in haystack:
            return "jira"
        return None

    def _external_item_id_from_request(self, provider: str, external_item_id: str = "", external_issue_key: str = "", text: str = "") -> str:
        explicit = (external_item_id or external_issue_key or "").strip()
        if explicit:
            return explicit
        if provider == "jira":
            return self._parse_jira_key_from_text(text or "") or ""
        if provider == "trello":
            patterns = (
                r"\b(?:card|trello\s+card)\s+(?:id\s+)?([a-f0-9]{8,32})\b",
                r"\btrello\.com/c/([A-Za-z0-9]+)\b",
                r"\b([a-f0-9]{24})\b",
            )
            for pattern in patterns:
                match = re.search(pattern, text or "", re.IGNORECASE)
                if match:
                    return match.group(1)
        return ""

    def _find_external_board(self, provider: str, board_id: Any = None, board_name: str = "", text: str = "") -> tuple[Optional[dict], list[dict]]:
        boards = self._fetch_external_boards().get(provider, [])
        if not boards:
            return None, []

        wanted_id = str(board_id or "").strip()
        if wanted_id:
            for board in boards:
                if str(board.get("id") or "") == wanted_id:
                    return board, boards

        candidates = [board_name or ""]
        cleaned_text = (text or "").lower()
        for marker in (provider, "board", "card", "ticket", "issue"):
            cleaned_text = cleaned_text.replace(marker, " ")
        candidates.append(cleaned_text)

        for candidate in candidates:
            candidate = re.sub(r"\s+", " ", candidate.lower()).strip()
            if not candidate:
                continue
            candidate_words = set(re.findall(r"[a-z0-9]+", candidate))
            strong_match: Optional[dict] = None
            weak_matches: List[dict] = []
            for board in boards:
                # Match on the board name and, for Jira, its project name/display
                # name so a board like 'STK board' resolves for "FieldOps".
                aliases = [
                    (board.get("name") or "").lower(),
                    (board.get("project_name") or "").lower(),
                    (board.get("display_name") or "").lower(),
                ]
                if any(alias and (alias in candidate or candidate in alias) for alias in aliases):
                    strong_match = board
                    break
                project_key = (board.get("project_key") or "").strip().lower()
                if project_key and re.search(rf"\b{re.escape(project_key)}\b", candidate):
                    strong_match = board
                    break
                # Weak match: a distinctive project-name word inside the sentence.
                project_words = {
                    w
                    for w in re.findall(r"[a-z0-9]+", (board.get("project_name") or "").lower())
                    if len(w) >= 4
                }
                if project_words & candidate_words:
                    weak_matches.append(board)
            if strong_match is not None:
                return strong_match, boards
            if len(weak_matches) == 1:
                return weak_matches[0], boards

        if len(boards) == 1:
            return boards[0], boards
        return None, boards

    def _jira_domain(self, acct: dict) -> str:
        domain = (acct.get("domain") or "").strip()
        if domain:
            return domain.replace("https://", "").replace("http://", "").strip("/")
        server_url = (acct.get("server_url") or "").strip().rstrip("/")
        if server_url:
            return server_url.replace("https://", "").replace("http://", "").split("/")[0]
        return ""

    def _jira_project_key_for_board(self, acct: dict, board: dict) -> str:
        key = (board.get("project_key") or board.get("projectKey") or "").strip()
        if key:
            return key
        domain = self._jira_domain(acct)
        if not domain or not board.get("id"):
            return ""
        try:
            import requests
            from requests.auth import HTTPBasicAuth

            resp = requests.get(
                f"https://{domain}/rest/agile/1.0/board/{board['id']}/configuration",
                auth=HTTPBasicAuth(acct["email"], acct["api_token"]),
                headers={"Accept": "application/json"},
                timeout=10,
            )
            if resp.status_code == 200:
                location = (resp.json() or {}).get("location") or {}
                return (location.get("projectKey") or "").strip()
        except Exception:
            logger.debug("Could not fetch Jira board configuration", exc_info=True)
        return ""

    def _create_external_ticket(
        self,
        provider: str,
        board: dict,
        text: str = "",
        lane_name: str = "",
        title: str = "",
        description: str = "",
        priority: str = "medium",
    ) -> str:
        provider = provider.lower().strip()
        acct = self._account_for_provider(provider)
        if not acct:
            return voice_then_reference(
                f"Connect a valid {provider.title()} account before I create that remotely.",
                f"No valid {provider.title()} account is configured. Open Settings → Advanced → {provider.title()} and validate the account.",
            )

        if not title and not description:
            summary = self._summarise_for_ticket(text)
            if isinstance(summary, list):
                summary = summary[0] if summary else {}
            title = (summary or {}).get("title") or ""
            description = (summary or {}).get("description") or ""
        elif not title:
            title = description[:80]
        elif not description:
            description = text or title

        title = _sanitize_ticket_title(title or "") or "New Ticket"
        description = (description or text or title).strip()
        description, skill_recommendations = _append_recommended_skills(title, description, text)

        if provider == "trello":
            from distr.core.integrations.trello_api import TrelloAPI

            api = TrelloAPI(acct["api_key"], acct["api_token"])
            lists = api.get_lists(str(board["id"]))
            if not lists:
                return voice_then_reference(
                    "I found that Trello board, but it has no writable lists.",
                    f"Trello board '{board.get('name')}' has no open lists.",
                )
            target_list = None
            if lane_name:
                lane_lower = lane_name.lower().strip()
                for item in lists:
                    list_name = (item.get("name") or "").lower()
                    if lane_lower == list_name or lane_lower in list_name or list_name in lane_lower:
                        target_list = item
                        break
            target_list = target_list or lists[0]
            created = api.create_card(str(target_list["id"]), title, description)
            if not created:
                return voice_then_reference(
                    "Trello did not create the card.",
                    f"Trello create failed for board '{board.get('name')}', list '{target_list.get('name')}'.",
                )
            card_id = created.get("id") or ""
            card_url = created.get("url") or ""
            ref = (
                f"Created Trello card '{created.get('name') or title}' on board '{board.get('name')}', "
                f"list '{target_list.get('name')}' (ID {card_id})"
            )
            if card_url:
                ref += f"\nURL: {card_url}"
            if skill_recommendations:
                ref += "\nRecommended skills: " + ", ".join(rec.name for rec in skill_recommendations)
            return voice_then_reference(f"I created the Trello card {title}.", ref)

        if provider == "jira":
            import requests
            from requests.auth import HTTPBasicAuth

            domain = self._jira_domain(acct)
            project_key = self._jira_project_key_for_board(acct, board)
            if not domain or not project_key:
                return voice_then_reference(
                    "I found Jira, but I could not determine the project key for that board.",
                    f"Missing Jira domain or project key for board '{board.get('name')}' (ID {board.get('id')}).",
                )
            payload = {
                "fields": {
                    "project": {"key": project_key},
                    "summary": title,
                    "description": {
                        "type": "doc",
                        "version": 1,
                        "content": [
                            {
                                "type": "paragraph",
                                "content": [{"type": "text", "text": description or title}],
                            }
                        ],
                    },
                    "issuetype": {"name": "Task"},
                }
            }
            resp = requests.post(
                f"https://{domain}/rest/api/3/issue",
                auth=HTTPBasicAuth(acct["email"], acct["api_token"]),
                headers={"Accept": "application/json", "Content-Type": "application/json"},
                json=payload,
                timeout=10,
            )
            if resp.status_code not in (200, 201):
                return voice_then_reference(
                    "Jira did not create the issue.",
                    f"Jira create failed with HTTP {resp.status_code}: {resp.text[:500]}",
                )
            data = resp.json() or {}
            issue_key = data.get("key") or data.get("id") or ""
            issue_url = f"https://{domain}/browse/{issue_key}" if issue_key else ""
            ref = f"Created Jira issue '{title}' on board '{board.get('name')}' (Project {project_key}, Key {issue_key})"
            if issue_url:
                ref += f"\nURL: {issue_url}"
            if skill_recommendations:
                ref += "\nRecommended skills: " + ", ".join(rec.name for rec in skill_recommendations)
            return voice_then_reference(f"I created the Jira issue {issue_key or title}.", ref)

        return voice_then_reference(
            "I do not know how to create tickets for that remote provider yet.",
            f"Unsupported external ticket provider: {provider}",
        )

    def _trello_list_for_lane(self, board: dict, lane_name: str) -> tuple[Optional[dict], list[dict]]:
        from distr.core.integrations.trello_api import TrelloAPI

        acct = self._account_for_provider("trello")
        if not acct:
            return None, []
        api = TrelloAPI(acct["api_key"], acct["api_token"])
        lists = api.get_lists(str(board["id"]))
        if not lists:
            return None, []
        lane_lower = (lane_name or "").lower().strip()
        if lane_lower:
            for item in lists:
                list_name = (item.get("name") or "").lower()
                if lane_lower == list_name or lane_lower in list_name or list_name in lane_lower:
                    return item, lists
        return lists[0], lists

    def _jira_transition_id_for_status(self, acct: dict, issue_key: str, status_name: str) -> tuple[str, list[str]]:
        import requests
        from requests.auth import HTTPBasicAuth

        domain = self._jira_domain(acct)
        if not domain:
            return "", []
        resp = requests.get(
            f"https://{domain}/rest/api/3/issue/{issue_key}/transitions",
            auth=HTTPBasicAuth(acct["email"], acct["api_token"]),
            headers={"Accept": "application/json"},
            timeout=10,
        )
        if resp.status_code != 200:
            return "", []
        transitions = (resp.json() or {}).get("transitions") or []
        wanted = (status_name or "").lower().strip()
        names = [(item.get("name") or "").strip() for item in transitions]
        for item in transitions:
            name = (item.get("name") or "").lower().strip()
            if wanted and (wanted == name or wanted in name or name in wanted):
                return str(item.get("id") or ""), names
        return "", names

    def _action_external_ticket(
        self,
        action: str,
        text: str = "",
        board_name: str = "",
        board_id: Any = None,
        lane_name: str = "",
        title: str = "",
        description: str = "",
        external_item_id: str = "",
        external_issue_key: str = "",
        comment_text: str = "",
    ) -> str:
        provider = self._remote_provider_from_request(text, board_name)
        if not provider:
            return voice_then_reference(
                "Tell me whether this is for Trello or Jira.",
                "Remote ticket action requires provider context: include Trello or Jira in text/board_name.",
            )

        item_id = self._external_item_id_from_request(
            provider,
            external_item_id=external_item_id,
            external_issue_key=external_issue_key,
            text=text,
        )
        if not item_id:
            return voice_then_reference(
                f"I need the {provider.title()} item id before I can change it.",
                f"Missing remote item id. Pass external_item_id for Trello or external_issue_key for Jira.",
            )

        acct = self._account_for_provider(provider)
        if not acct:
            return voice_then_reference(
                f"Connect a valid {provider.title()} account before I change that remotely.",
                f"No valid {provider.title()} account is configured.",
            )

        if provider == "trello":
            from distr.core.integrations.trello_api import TrelloAPI

            api = TrelloAPI(acct["api_key"], acct["api_token"])
            if action == "update_external_ticket":
                updated = api.update_card(item_id, name=title or None, desc=description or None)
                if not updated:
                    return voice_then_reference(
                        "Trello did not update the card.",
                        f"Trello update failed for card {item_id}.",
                    )
                ref = f"Updated Trello card {item_id}"
                if updated.get("url"):
                    ref += f"\nURL: {updated['url']}"
                return voice_then_reference("I updated that Trello card.", ref)

            if action == "move_external_ticket":
                external_board, external_boards = self._find_external_board(provider, board_id=board_id, board_name=board_name, text=text)
                if not external_board:
                    if external_boards:
                        names = ", ".join(
                            f"'{b.get('name')}' (ID {b.get('id')}){self._format_jira_project_suffix(b)}"
                            for b in external_boards[:25]
                        )
                        return voice_then_reference("Tell me which Trello board that card is on.", f"Available Trello boards: {names}")
                    return voice_then_reference("I could not find connected Trello boards.", "No Trello boards are available.")
                target_list, lists = self._trello_list_for_lane(external_board, lane_name)
                if not target_list:
                    return voice_then_reference(
                        "I could not find that Trello list.",
                        f"Available lists: {', '.join((item.get('name') or '') for item in lists) or '(none)'}",
                    )
                moved = api.move_card(item_id, str(target_list["id"]))
                if not moved:
                    return voice_then_reference("Trello did not move the card.", f"Trello move failed for card {item_id}.")
                return voice_then_reference(
                    f"I moved that Trello card to {target_list.get('name')}.",
                    f"Moved Trello card {item_id} to list '{target_list.get('name')}' on board '{external_board.get('name')}'.",
                )

            comment = (comment_text or description or text or "").strip()
            if not comment:
                return voice_then_reference("Give me the comment text to add.", "Missing comment_text.")
            created = api.add_comment_to_card(item_id, comment)
            if not created:
                return voice_then_reference("Trello did not add the comment.", f"Trello comment failed for card {item_id}.")
            return voice_then_reference("I added the comment to that Trello card.", f"Commented on Trello card {item_id}.")

        if provider == "jira":
            import requests
            from requests.auth import HTTPBasicAuth

            domain = self._jira_domain(acct)
            if not domain:
                return voice_then_reference("I could not find the Jira domain.", "Jira account is missing domain/server_url.")

            if action == "update_external_ticket":
                fields: dict[str, Any] = {}
                if title:
                    fields["summary"] = title
                if description:
                    fields["description"] = {
                        "type": "doc",
                        "version": 1,
                        "content": [{"type": "paragraph", "content": [{"type": "text", "text": description}]}],
                    }
                if not fields:
                    return voice_then_reference("Tell me what to update on the Jira issue.", "No Jira update fields were provided.")
                resp = requests.put(
                    f"https://{domain}/rest/api/3/issue/{item_id}",
                    auth=HTTPBasicAuth(acct["email"], acct["api_token"]),
                    headers={"Accept": "application/json", "Content-Type": "application/json"},
                    json={"fields": fields},
                    timeout=10,
                )
                if resp.status_code not in (200, 204):
                    return voice_then_reference("Jira did not update the issue.", f"Jira update failed with HTTP {resp.status_code}: {resp.text[:500]}")
                return voice_then_reference("I updated that Jira issue.", f"Updated Jira issue {item_id}\nURL: https://{domain}/browse/{item_id}")

            if action == "move_external_ticket":
                transition_id, transition_names = self._jira_transition_id_for_status(acct, item_id, lane_name)
                if not transition_id:
                    return voice_then_reference(
                        "I could not find a matching Jira transition.",
                        f"Available Jira transitions for {item_id}: {', '.join(transition_names) or '(none)'}",
                    )
                resp = requests.post(
                    f"https://{domain}/rest/api/3/issue/{item_id}/transitions",
                    auth=HTTPBasicAuth(acct["email"], acct["api_token"]),
                    headers={"Accept": "application/json", "Content-Type": "application/json"},
                    json={"transition": {"id": transition_id}},
                    timeout=10,
                )
                if resp.status_code not in (200, 204):
                    return voice_then_reference("Jira did not transition the issue.", f"Jira transition failed with HTTP {resp.status_code}: {resp.text[:500]}")
                return voice_then_reference(f"I moved that Jira issue to {lane_name}.", f"Transitioned Jira issue {item_id} using transition {transition_id}.")

            comment = (comment_text or description or "").strip()
            if not comment:
                return voice_then_reference("Give me the comment text to add.", "Missing comment_text.")
            payload = {
                "body": {
                    "type": "doc",
                    "version": 1,
                    "content": [{"type": "paragraph", "content": [{"type": "text", "text": comment}]}],
                }
            }
            resp = requests.post(
                f"https://{domain}/rest/api/3/issue/{item_id}/comment",
                auth=HTTPBasicAuth(acct["email"], acct["api_token"]),
                headers={"Accept": "application/json", "Content-Type": "application/json"},
                json=payload,
                timeout=10,
            )
            if resp.status_code not in (200, 201, 204):
                return voice_then_reference("Jira did not add the comment.", f"Jira comment failed with HTTP {resp.status_code}: {resp.text[:500]}")
            return voice_then_reference("I added the comment to that Jira issue.", f"Commented on Jira issue {item_id}.")

        return voice_then_reference("I do not know that remote provider.", f"Unsupported external ticket provider: {provider}")

    # ── Main dispatch ─────────────────────────────────────────────────────

    def _run(
        self,
        text: str = "",
        action: str = "create_ticket",
        board_name: str = "",
        board_id: int = 0,
        target_board_name: str = "",
        target_board_id: int = 0,
        lane_name: str = "",
        title: str = "",
        description: str = "",
        tickets: Optional[List[dict]] = None,
        skip_existing_titles: bool = True,
        priority: str = "medium",
        complexity: str = "",
        ticket_id: int = 0,
        file_path: str = "",
        url: str = "",
        todo_text: str = "",
        linked_project_id: int = 0,
        project_id: int = 0,
        project_name: str = "",
        linked_workflow_id: int = 0,
        send_to_cli: bool = False,
        jid_phone: str = "",
        jid: str = "",
        message_ids: Optional[List[int]] = None,
        message_limit: int = 50,
        unprocessed_only: bool = False,
        external_issue_key: str = "",
        external_item_id: str = "",
        comment_text: str = "",
        source_provider: str = "",
        source_external_id: str = "",
        source_thread_id: str = "",
        source_contact: str = "",
        source_url: str = "",
        source_label: str = "",
        keep_id: int = 0,
        duplicate_id: int = 0,
        allow_cross_project: bool = False,
        **kwargs,
    ) -> str:
        try:
            action = (action or "create_ticket").strip().lower().replace(" ", "_")
            message_ids = message_ids or []
            tickets = tickets or []
            logger.info("KanbanTicketTool: action=%s board_name=%s board_id=%s title=%s",
                        action, board_name, board_id, title[:50] if title else "")

            # If the model routes to list_boards for an active-board question,
            # force a concise active-board response instead of dumping all boards.
            text_norm = (text or "").strip().lower()
            if action == "list_boards" and any(
                phrase in text_norm
                for phrase in (
                    "which board is active",
                    "what is the active board",
                    "what's the active board",
                    "active board",
                    "current board",
                    "board in use",
                    "in use board",
                )
            ):
                return self._action_get_active_board()

            # Natural phrasing: user wants to explore a ticket in chat without a formal action name.
            if action == "create_ticket" and "whatsapp" in text_norm and any(
                phrase in text_norm
                for phrase in ("feed", "messages", "message", "came in", "new", "snapshot")
            ):
                if any(phrase in text_norm for phrase in ("create", "ticket", "snapshot")):
                    action = "whatsapp_project_snapshot_to_ticket"
                else:
                    action = "whatsapp_project_feed"

            if action == "create_ticket" and any(
                phrase in text_norm
                for phrase in ("mp web dev", "store front", "store front", "storefront")
            ) and any(
                phrase in text_norm
                for phrase in ("group", "chat", "message", "photo", "screenshot", "screen shot")
            ):
                action = "whatsapp_project_feed"

            if action == "create_ticket" and any(
                phrase in text_norm
                for phrase in (
                    "let's talk about this ticket",
                    "lets talk about this ticket",
                    "talk about this ticket",
                    "discuss this ticket",
                    "let's discuss this ticket",
                    "lets discuss this ticket",
                    "load this ticket",
                    "open this ticket",
                    "think through this ticket",
                    "help me with this ticket",
                )
            ):
                action = "discuss_ticket"

            if action in ("create_ticket", "list_boards") and re.search(r"\bopen\b", text_norm):
                if re.search(
                    r"\b(ticket\s+board|kanban(?:\s+board)?|boards?\s+view|jira\s+board|trello\s+board)\b",
                    text_norm,
                ):
                    action = "open_board"
                elif re.search(r"\bopen\s+(?:the\s+)?(?:(?:local|jira|trello)\s+)?\w.+\s+board\b", text_norm):
                    action = "open_board"

            if action == "list_boards":
                return self._action_list_boards()
            elif action in ("get_active_board", "active_board", "which_board_is_active", "current_board"):
                return self._action_get_active_board()
            elif action == "create_board":
                return self._action_create_board(board_name or text)
            elif action in ("update_board", "edit_board"):
                return self._action_update_board(
                    board_id or None,
                    board_name or None,
                    name=title or None,
                    description=description if "description" in kwargs or description else None,
                    default_project_id=linked_project_id or None,
                )
            elif action == "delete_board":
                return self._action_delete_board(board_id or None, board_name or None)
            elif action == "list_lanes":
                return self._action_list_lanes(board_id or None, board_name or None)
            elif action == "create_ticket":
                return self._action_create_ticket(
                    text=text, board_name=board_name, board_id=board_id or None,
                    lane_name=lane_name, title=title, description=description,
                    priority=priority,
                    linked_project_id=linked_project_id or None,
                    linked_workflow_id=linked_workflow_id or None,
                    send_to_cli=send_to_cli,
                    complexity=complexity,
                    project_name=project_name,
                    source_provider=source_provider,
                    source_external_id=source_external_id,
                    source_thread_id=source_thread_id,
                    source_contact=source_contact,
                    source_url=source_url,
                    source_label=source_label,
                )
            elif action == "create_ticket_batch":
                return self._action_create_ticket_batch(
                    tickets=tickets,
                    board_name=board_name,
                    board_id=board_id or None,
                    lane_name=lane_name,
                    linked_project_id=linked_project_id or None,
                    linked_workflow_id=linked_workflow_id or None,
                    skip_existing_titles=skip_existing_titles,
                )
            elif action == "list_tickets":
                return self._action_list_tickets(board_id or None, board_name or None, lane_name or None)
            elif action in ("list_trello_tickets", "list_jira_tickets", "list_external_tickets"):
                provider = "trello" if "trello" in action else "jira" if "jira" in action else (text.split()[0] if text else "trello")
                ext_board_id = str(board_id) if board_id else ""
                matched_board = None
                if not ext_board_id and (board_name or text):
                    matched_board, _ = self._find_external_board(
                        provider,
                        board_id=None,
                        board_name=board_name,
                        text=text,
                    )
                    if matched_board:
                        ext_board_id = str(matched_board.get("id") or "")
                if not ext_board_id:
                    return voice_then_reference(
                        f"Say which {provider} board to use, or list boards first.",
                        f"Please specify a board. Use action='list_boards' to see available {provider} boards.",
                    )
                tickets = self._fetch_external_tickets(provider, ext_board_id)
                if not tickets:
                    return voice_then_reference(
                        "That board came back with no tickets.",
                        f"No tickets found on {provider} board {ext_board_id}.",
                    )
                lines = [f"#{t['id']} {t['title']}" + (f" [{t.get('status', '')}]" if t.get('status') else "") for t in tickets[:30]]
                board_label = ""
                if matched_board:
                    board_label = f" '{matched_board.get('name')}'{self._format_jira_project_suffix(matched_board)}"
                ref = f"{provider.title()} board{board_label} tickets ({len(tickets)}):\n" + "\n".join(lines)
                spoken = f"I pulled your {provider} board; there are {len(tickets)} items. Details are below."
                return voice_then_reference(spoken, ref)
            elif action in ("update_external_ticket", "move_external_ticket", "comment_external_ticket"):
                return self._action_external_ticket(
                    action=action,
                    text=text,
                    board_name=board_name,
                    board_id=board_id or None,
                    lane_name=lane_name,
                    title=title,
                    description=description,
                    external_item_id=external_item_id or kwargs.get("external_card_id", ""),
                    external_issue_key=external_issue_key,
                    comment_text=comment_text or kwargs.get("comment", ""),
                )
            elif action == "get_ticket":
                return self._action_get_ticket(ticket_id or self._last_ticket_id)
            elif action in ("discuss_ticket", "talk_about_ticket", "prepare_ticket_discussion"):
                return self._action_discuss_ticket(
                    ticket_id=ticket_id,
                    text=text,
                    external_issue_key=external_issue_key,
                )
            elif action == "update_ticket":
                return self._action_update_ticket(
                    ticket_id or self._last_ticket_id, title=title,
                    description=description, priority=priority, lane_name=lane_name,
                    linked_project_id=linked_project_id or None,
                    linked_workflow_id=linked_workflow_id or None,
                    send_to_cli=send_to_cli,
                    complexity=complexity,
                )
            elif action == "move_ticket":
                parsed_id, parsed_lane = parse_move_ticket_instruction(
                    text, ticket_id, lane_name
                )
                parsed_id = parsed_id or self._last_ticket_id
                if parsed_id:
                    self._last_ticket_id = parsed_id
                has_board_hint = bool(
                    target_board_name
                    or kwargs.get("destination_board_name")
                    or target_board_id
                    or kwargs.get("destination_board_id")
                    or board_name
                    or board_id
                    or str(text or "").strip()
                )
                if not parsed_id or (not parsed_lane and not has_board_hint):
                    return missing_move_ticket_params_error(parsed_id, parsed_lane, text)
                return self._action_move_ticket(
                    parsed_id,
                    parsed_lane,
                    target_board_name=target_board_name or kwargs.get("destination_board_name", ""),
                    target_board_id=target_board_id or kwargs.get("destination_board_id", 0) or None,
                    board_name=board_name,
                    board_id=board_id or None,
                    text=text,
                    reason=kwargs.get("move_reason", ""),
                )
            elif action == "delete_ticket":
                return self._action_delete_ticket(ticket_id or self._last_ticket_id)
            elif action in ("merge_ticket", "merge_tickets", "merge"):
                return self._action_merge_ticket(
                    keep_id=keep_id or kwargs.get("keep_ticket_id") or 0,
                    duplicate_id=duplicate_id or kwargs.get("duplicate_ticket_id") or 0,
                    allow_cross_project=allow_cross_project or bool(kwargs.get("allow_cross_project")),
                    text=text,
                )
            elif action == "attach_file":
                return self._action_attach_file(ticket_id or self._last_ticket_id, file_path)
            elif action == "delete_file":
                return self._action_delete_file(ticket_id or self._last_ticket_id, file_path)
            elif action == "add_todo":
                return self._action_add_todo(ticket_id or self._last_ticket_id, todo_text or text)
            elif action == "toggle_todo":
                return self._action_toggle_todo(ticket_id or self._last_ticket_id, todo_text or text)
            elif action == "delete_todo":
                return self._action_delete_todo(ticket_id or self._last_ticket_id, todo_text or text)
            elif action == "add_link":
                return self._action_add_link(ticket_id or self._last_ticket_id, title, url)
            elif action == "delete_link":
                return self._action_delete_link(ticket_id or self._last_ticket_id, url)
            elif action == "send_to_project":
                return self._action_send_to_project(ticket_id or self._last_ticket_id)
            elif action in ("activate_board", "set_board", "use_board"):
                return self._action_activate_board(board_id or None, board_name or text)
            elif action in ("open_board", "open_ticket_board", "show_board"):
                return self._action_open_board(
                    board_id=board_id or None,
                    board_name=board_name or "",
                    source_provider=source_provider or "",
                    text=text,
                )
            elif action in ("send_to_cli", "push_to_cli", "run_cli"):
                # Explicit ticket only: a remembered or "first on the board" ticket once sent the
                # wrong work (ticket 290 instead of 335) to a worker.
                return self._action_send_to_cli(ticket_id)
            elif action in ("approve_proposal", "decline_proposal", "approve", "decline"):
                # the owner said "approve" / "decline" (remote voice, desktop). Same decision as the Telegram button:
                # one dispatch key, the card edited, the Tensology copy updated.
                return self._action_decide_proposal("approve" if action.startswith("approve") else "decline", ticket_id)
            elif action in ("workflow_overview", "board_overview"):
                return self._action_workflow_overview()
            elif action in ("whatsapp_sync", "wa_sync", "sync_whatsapp"):
                return self._action_whatsapp_sync()
            elif action in (
                "whatsapp_latest_activity",
                "whatsapp_latest",
                "whatsapp_last_message",
                "whatsapp_recent_activity",
                "wa_latest",
                "wa_last_message",
            ):
                return self._action_whatsapp_latest_activity(limit=message_limit)
            elif action in ("whatsapp_work_overview", "wa_work_overview", "whatsapp_relevant_messages", "whatsapp_triage"):
                return self._action_whatsapp_work_overview(limit=message_limit, unprocessed_only=unprocessed_only)
            elif action in ("whatsapp_project_feed", "wa_project_feed", "project_whatsapp_feed", "whatsapp_board_feed"):
                return self._action_whatsapp_project_feed(
                    project_id=project_id or linked_project_id or None,
                    project_name=project_name,
                    board_id=board_id or None,
                    board_name=board_name,
                    text=text,
                    limit=message_limit,
                )
            elif action in ("whatsapp_list_contacts", "wa_list_contacts", "whatsapp_contacts", "wa_contacts"):
                return self._action_whatsapp_list_contacts(limit=message_limit)
            elif action in ("whatsapp_list_chats", "wa_list_chats"):
                return self._action_whatsapp_list_chats(limit=message_limit)
            elif action in ("whatsapp_list_messages", "wa_list_messages", "whatsapp_read"):
                return self._action_whatsapp_list_messages(
                    jid_phone=jid_phone or text,
                    limit=message_limit,
                    unprocessed_only=unprocessed_only,
                )
            elif action in ("whatsapp_mark_processed", "wa_mark_processed", "whatsapp_update_message_state", "whatsapp_mark_handled"):
                return self._action_whatsapp_mark_processed(
                    jid_phone=jid_phone,
                    message_ids=message_ids,
                    processed=not bool(unprocessed_only),
                )
            elif action in ("whatsapp_snapshot_to_ticket", "wa_snapshot_to_ticket", "snapshot_whatsapp"):
                return self._action_whatsapp_snapshot_to_ticket(
                    board_id=board_id or None,
                    board_name=board_name,
                    jid_phone=jid_phone,
                    message_ids=message_ids,
                    title=title,
                )
            elif action in ("whatsapp_project_snapshot_to_ticket", "wa_project_snapshot_to_ticket", "snapshot_project_whatsapp", "snapshot_whatsapp_feed"):
                return self._action_whatsapp_project_snapshot_to_ticket(
                    project_id=project_id or linked_project_id or None,
                    project_name=project_name,
                    board_id=board_id or None,
                    board_name=board_name,
                    text=text,
                    title=title,
                    message_ids=message_ids,
                    limit=message_limit,
                )
            elif action in ("whatsapp_send_message", "wa_send_message", "send_whatsapp"):
                return self._action_whatsapp_send_message(jid=jid, jid_phone=jid_phone, text=text or description or title)
            elif action in ("whatsapp_set_draft", "wa_set_draft", "set_whatsapp_draft"):
                return self._action_whatsapp_set_draft(
                    jid=jid,
                    jid_phone=jid_phone,
                    text=text or description or title,
                    board_id=board_id or None,
                    board_name=board_name,
                )
            elif action in ("whatsapp_get_draft", "wa_get_draft", "get_whatsapp_draft"):
                return self._action_whatsapp_get_draft(
                    jid_phone=jid_phone,
                    board_id=board_id or None,
                    board_name=board_name,
                )
            elif action in ("whatsapp_list_drafts", "wa_list_drafts", "list_whatsapp_drafts"):
                return self._action_whatsapp_list_drafts()
            else:
                ref = (
                    f"Unknown action '{action}'. Valid actions: list_boards, get_active_board, open_board, create_board, update_board, delete_board, "
                    "activate_board, list_lanes, create_ticket, list_tickets, get_ticket, discuss_ticket, update_ticket, "
                    "move_ticket, merge_ticket, update_external_ticket, move_external_ticket, comment_external_ticket, "
                    "delete_ticket, attach_file, delete_file, add_todo, toggle_todo, "
                    "delete_todo, add_link, delete_link, send_to_project, send_to_cli, approve_proposal, decline_proposal, workflow_overview, "
                    "whatsapp_sync, whatsapp_latest_activity, whatsapp_work_overview, whatsapp_project_feed, whatsapp_list_contacts, "
                    "whatsapp_list_chats, whatsapp_list_messages, whatsapp_mark_processed, "
                    "whatsapp_snapshot_to_ticket, whatsapp_project_snapshot_to_ticket, whatsapp_send_message, "
                    "whatsapp_set_draft, whatsapp_get_draft, whatsapp_list_drafts"
                )
                return voice_then_reference(
                    "That ticket-board action name did not match anything I know how to run.",
                    ref,
                )

        except Exception as e:
            logger.error("KanbanTicketTool error: %s", e, exc_info=True)
            return voice_then_reference(
                "Something went wrong while running that ticket command.",
                f"Error: {e}",
            )

    async def _arun(self, **kwargs) -> str:
        return self._run(**kwargs)

    # ── Ticket text helpers (get_ticket / discuss_ticket) ───────────────────

    def _plain_ticket_description(self, raw: Optional[str]) -> str:
        s = (raw or "").strip()
        if not s:
            return "(none)"
        if "<" not in s and ">" not in s:
            return s
        plain = re.sub(r"<[^>]+>", " ", s)
        plain = re.sub(r"\s+", " ", plain).strip()
        return plain or "(none)"

    def _parse_jira_key_from_text(self, txt: str) -> Optional[str]:
        if not txt:
            return None
        m = re.search(r"\b([A-Z][A-Z0-9]+-\d+)\b", txt.upper())
        return m.group(1) if m else None

    def _parse_numeric_ticket_id_from_text(self, txt: str) -> Optional[int]:
        if not txt:
            return None
        for pat in (r"\bticket\s*#?\s*(\d+)\b", r"#\s*(\d+)\b"):
            m = re.search(pat, txt, re.I)
            if m:
                return int(m.group(1))
        return None

    def _find_ticket_id_by_external_key(self, key: str) -> Optional[int]:
        key_u = (key or "").strip().upper()
        if not key_u:
            return None
        from sqlalchemy import func

        from distr.core.db.kanban import KanbanTicket

        with self._get_session() as s:
            t = (
                s.query(KanbanTicket)
                .filter(KanbanTicket.external_id.isnot(None))
                .filter(func.upper(KanbanTicket.external_id) == key_u)
                .first()
            )
            return int(t.id) if t else None

    def _discuss_ticket_no_local_shadow_for_key(self, key: str) -> str:
        """External Jira/Trello key with no local KanbanTicket row — do not sound like missing chat context."""
        key = (key or "").strip()
        return voice_then_reference(
            "That issue is not copied onto a local Ticket Board row yet, but the ticket details the user already "
            "put in this chat are enough to discuss — continue from there.",
            (
                f"[discuss_ticket] No KanbanTicket with external_id '{key}'. "
                "If this thread began with '[Ticket Board — discuss this ticket]', the user message already carries "
                "title, URL, priority, and labels for that external issue — do not report missing context or call this "
                "tool again for the same key. Suggest **Copy to local board** only if they need a database ticket id or "
                "send-to-project from the app."
            ),
        )

    def _ticket_detail_parts(self, t) -> List[str]:
        """Body lines for get_ticket / discuss_ticket (ORM KanbanTicket inside an open session)."""
        files = [(f.filename or "").strip() for f in t.files] if t.files else []
        todos = [
            f"{'[x]' if td.done else '[ ]'} {(td.text or '').strip()}"
            for td in t.todos
        ] if t.todos else []
        links = [f"{(l.title or '').strip()}: {(l.url or '').strip()}" for l in t.links] if t.links else []
        desc = self._plain_ticket_description(t.description)
        parts = [f"Ticket #{t.id}: {t.title}"]
        board = t.lane.board if (t.lane and getattr(t.lane, "board", None)) else None
        if board is not None:
            b_src = (getattr(board, "source", None) or "database").strip().lower()
            b_src_label = "local" if b_src == "database" else b_src
            ext_bid = (getattr(board, "external_board_id", None) or "").strip()
            ext_part = f", external_board_id={ext_bid}" if ext_bid else ""
            parts.append(f"Board: {board.name} (ID {board.id}, {b_src_label}{ext_part})")
        parts.extend([
            f"Lane: {t.lane.name if t.lane else '?'}",
            f"Priority: {t.priority}",
            f"Complexity: {normalize_ticket_complexity(getattr(t, 'complexity', None))}",
            f"Description: {desc}",
            f"Send to CLI: {'Yes' if t.send_to_cli else 'No'}",
        ])
        project_id = getattr(t, "linked_project_id", None) or (
            getattr(board, "default_project_id", None) if board is not None else None
        )
        if project_id:
            try:
                sess = getattr(getattr(t, "_sa_instance_state", None), "session", None)
                if sess is not None:
                    ext_link = self._project_external_link_in_session(sess, int(project_id))
                    if ext_link:
                        prov_title = ext_link["provider"].title()
                        bname = f" ({ext_link['board_name']})" if ext_link.get("board_name") else ""
                        parts.append(
                            f"Project external board: {prov_title} board {ext_link['board_id']}{bname}"
                        )
            except Exception:
                pass
        source_provider = (getattr(t, "source_provider", None) or "").strip()
        if source_provider:
            source_bits = [source_provider]
            if getattr(t, "source_contact", None):
                source_bits.append(f"contact={t.source_contact}")
            if getattr(t, "source_external_id", None):
                source_bits.append(f"id={t.source_external_id}")
            if getattr(t, "source_thread_id", None):
                source_bits.append(f"thread={t.source_thread_id}")
            if getattr(t, "source_url", None):
                source_bits.append(f"url={t.source_url}")
            parts.append("Source: " + ", ".join(source_bits))
        ext_id = getattr(t, "external_id", None)
        if ext_id:
            parts.append(f"External ID: {ext_id}")
        wa_msg_id = getattr(t, "whatsapp_message_id", None)
        if wa_msg_id:
            parts.append(self._ticket_whatsapp_source_line(t))
        if files:
            parts.append(f"Files: {', '.join(files)}")
        if todos:
            parts.append(f"Todos: {'; '.join(todos)}")
        if links:
            parts.append(f"Links: {'; '.join(links)}")
        return parts

    def _ticket_whatsapp_source_line(self, t) -> str:
        """Human-readable WhatsApp provenance for ticket details."""
        wa_msg_id = getattr(t, "whatsapp_message_id", None)
        wa_id = getattr(t, "whatsapp_message_wa_id", None) or ""
        try:
            from distr.core.db import WhatsAppMessage

            msg = t._sa_instance_state.session.query(WhatsAppMessage).get(wa_msg_id)
            if msg:
                phone = msg.jid_phone or (msg.jid or "").split("@")[0] or "unknown"
                sender = msg.sender_push_name or msg.sender_phone or msg.sender_jid or "unknown"
                return (
                    f"WhatsApp source: chat={phone}, message_id={wa_msg_id}, "
                    f"wa_id={wa_id or msg.message_id or 'unknown'}, sender={sender}"
                )
        except Exception:
            pass
        return f"WhatsApp source: message_id={wa_msg_id}, wa_id={wa_id or 'unknown'}"

    # ── Action implementations ────────────────────────────────────────────

    @staticmethod
    def _format_jira_project_suffix(board: dict) -> str:
        project = (board.get("project_name") or "").strip()
        pkey = (board.get("project_key") or "").strip()
        label = f"{project} ({pkey})" if project and pkey else (project or pkey)
        return f" [project: {label}]" if label else ""

    @staticmethod
    def _project_external_link_in_session(session, project_id: int) -> Optional[dict]:
        """Return external Jira/Trello board link for a project, if configured."""
        from distr.core.db.kanban import KanbanBoard
        from distr.core.db.projects import Project

        proj = (
            session.query(Project)
            .filter(Project.id == project_id, Project.deleted_at.is_(None))
            .first()
        )
        if proj is not None:
            prov = (proj.provider or "").strip().lower()
            bid = (proj.board_id or "").strip()
            if prov in ("jira", "trello") and bid:
                return {
                    "provider": prov,
                    "board_id": bid,
                    "board_name": (proj.board_name or "").strip(),
                }
        ext_board = (
            session.query(KanbanBoard)
            .filter(
                KanbanBoard.default_project_id == project_id,
                KanbanBoard.source.in_(["jira", "trello"]),
                KanbanBoard.external_board_id.isnot(None),
            )
            .first()
        )
        if ext_board is not None:
            return {
                "provider": (ext_board.source or "").strip().lower(),
                "board_id": str(ext_board.external_board_id).strip(),
                "board_name": (ext_board.name or "").strip(),
            }
        return None

    def _project_external_link_maps(self) -> tuple[dict[int, dict], dict[tuple[str, str], str]]:
        """Map project_id -> external board link and (provider, ext_board_id) -> project name."""
        by_project: dict[int, dict] = {}
        by_ext_board: dict[tuple[str, str], str] = {}
        try:
            from distr.core.db.kanban import KanbanBoard
            from distr.core.db.projects import Project

            with self._get_session() as s:
                projects = s.query(Project).filter(Project.deleted_at.is_(None)).all()
                proj_names = {int(p.id): (p.name or "").strip() for p in projects}
                for p in projects:
                    prov = (p.provider or "").strip().lower()
                    bid = (p.board_id or "").strip()
                    if prov in ("jira", "trello") and bid:
                        by_project[int(p.id)] = {
                            "provider": prov,
                            "board_id": bid,
                            "board_name": (p.board_name or "").strip(),
                        }
                        if proj_names[int(p.id)]:
                            by_ext_board[(prov, bid)] = proj_names[int(p.id)]
                ext_boards = (
                    s.query(KanbanBoard)
                    .filter(
                        KanbanBoard.source.in_(["jira", "trello"]),
                        KanbanBoard.external_board_id.isnot(None),
                        KanbanBoard.default_project_id.isnot(None),
                    )
                    .all()
                )
                for eb in ext_boards:
                    pid = int(eb.default_project_id)
                    prov = (eb.source or "").strip().lower()
                    bid = str(eb.external_board_id).strip()
                    if not bid:
                        continue
                    by_project.setdefault(
                        pid,
                        {"provider": prov, "board_id": bid, "board_name": (eb.name or "").strip()},
                    )
                    if pid in proj_names and proj_names[pid]:
                        by_ext_board.setdefault((prov, bid), proj_names[pid])
        except Exception:
            pass
        return by_project, by_ext_board

    def _action_list_boards(self) -> str:
        active_board, _ = self._get_active_board(auto_recover=True)
        active_id = active_board["id"] if active_board else None
        boards = self._all_boards()
        project_ext_by_pid, ext_linked_project = self._project_external_link_maps()
        lines = []
        for b in boards:
            marker = ", ACTIVE" if active_id is not None and b["id"] == active_id else ""
            path = self._ticket_board_path("database", b["id"])
            ext_link = project_ext_by_pid.get(int(b["default_project_id"])) if b.get("default_project_id") else None
            link_suffix = ""
            if ext_link:
                link_suffix = f" [project linked to {ext_link['provider'].title()} board {ext_link['board_id']}]"
            lines.append(f"Board '{b['name']}' (ID {b['id']}, local{marker}){link_suffix} → {path}")

        # Also fetch external boards
        try:
            ext = self._fetch_external_boards()
            seen = set()
            for b in ext.get("trello", []):
                key = ("trello", str(b.get("id") or ""))
                if key in seen:
                    continue
                seen.add(key)
                path = self._ticket_board_path("trello", b["id"], b.get("url", ""))
                linked_name = ext_linked_project.get(key)
                linked_suffix = f" [linked project: {linked_name}]" if linked_name else ""
                lines.append(f"Board '{b['name']}' (Trello, ID {b['id']}){linked_suffix} → {path}")
            for b in ext.get("jira", []):
                key = ("jira", str(b.get("id") or ""))
                if key in seen:
                    continue
                seen.add(key)
                path = self._ticket_board_path("jira", b["id"])
                suffix = self._format_jira_project_suffix(b)
                linked_name = ext_linked_project.get(key)
                if linked_name:
                    suffix += f" [linked project: {linked_name}]"
                lines.append(f"Board '{b['name']}' (Jira, ID {b['id']}){suffix} → {path}")
        except Exception as e:
            logger.debug("Could not fetch external boards: %s", e)

        if not lines:
            return voice_then_reference(
                "You do not have any ticket boards yet; create one from the Board view.",
                "No Ticket boards found. You can create one in the Board UI.",
            )
        ref = "Available boards:\n" + "\n".join(lines)
        n = len(lines)
        spoken = (
            "You have one board available; details are below."
            if n == 1
            else f"I listed {n} boards, including local ones and any linked Trello or Jira boards."
        )
        return voice_then_reference(spoken, ref)

    def _action_get_active_board(self) -> str:
        board, was_recovered = self._get_active_board(auto_recover=True)
        if not board:
            return voice_then_reference(
                "There are no local ticket boards yet.",
                "No local Ticket boards found.",
            )
        if was_recovered:
            ref = f"No board was previously marked active. I set '{board['name']}' (ID {board['id']}) as active."
            spoken = f"No board was active before, so I set {board['name']} as your active board."
            return voice_then_reference(spoken, ref)
        ref = f"Active board is '{board['name']}' (ID {board['id']})."
        spoken = f"Your active board is {board['name']}."
        return voice_then_reference(spoken, ref)

    def _fetch_external_boards(self) -> Dict:
        """Fetch Trello and Jira boards from connected accounts."""
        result = {"trello": [], "jira": []}
        for acct in self._load_connected_accounts():
            provider = (acct.get("provider") or "").lower()
            if provider == "trello" and acct.get("api_key") and acct.get("api_token"):
                try:
                    import requests
                    resp = requests.get(
                        "https://api.trello.com/1/members/me/boards",
                        params={"key": acct["api_key"], "token": acct["api_token"], "fields": "name,url,closed"},
                        timeout=10,
                    )
                    if resp.status_code == 200:
                        for b in resp.json():
                            if not b.get("closed", False):
                                result["trello"].append({"id": b["id"], "name": b["name"], "url": b.get("url", "")})
                except Exception:
                    pass
            elif provider == "jira" and acct.get("email") and acct.get("api_token"):
                try:
                    import requests
                    from requests.auth import HTTPBasicAuth
                    domain = self._jira_domain(acct)
                    if domain:
                        start_at = 0
                        for _ in range(5):
                            resp = requests.get(
                                f"https://{domain}/rest/agile/1.0/board",
                                params={"startAt": start_at, "maxResults": 100},
                                auth=HTTPBasicAuth(acct["email"], acct["api_token"]),
                                headers={"Accept": "application/json"},
                                timeout=10,
                            )
                            if resp.status_code != 200:
                                break
                            payload = resp.json() or {}
                            values = payload.get("values", [])
                            for b in values:
                                location = b.get("location") or {}
                                result["jira"].append({
                                    "id": str(b["id"]),
                                    "name": b["name"],
                                    "project_key": location.get("projectKey") or "",
                                    "project_name": location.get("projectName") or "",
                                    "display_name": location.get("displayName") or "",
                                })
                            if payload.get("isLast", True) or not values:
                                break
                            start_at += len(values)
                except Exception:
                    pass
        return result

    def _fetch_external_tickets(self, provider: str, board_id: str) -> List[Dict]:
        """Fetch tickets/cards from an external Trello or Jira board."""
        import json as _json
        from distr.core.settings import load_settings_from_db
        settings = load_settings_from_db()
        raw = settings.get("connected_accounts") or "[]"
        if isinstance(raw, str):
            try:
                accounts = _json.loads(raw)
            except Exception:
                accounts = []
        else:
            accounts = raw if isinstance(raw, list) else []

        tickets = []
        for acct in accounts:
            acct_provider = (acct.get("provider") or "").lower()
            if provider == "trello" and acct_provider == "trello" and acct.get("api_key") and acct.get("api_token"):
                try:
                    import requests
                    resp = requests.get(
                        f"https://api.trello.com/1/boards/{board_id}/cards",
                        params={"key": acct["api_key"], "token": acct["api_token"], "fields": "name,desc,url,idList"},
                        timeout=10,
                    )
                    if resp.status_code == 200:
                        for c in resp.json():
                            tickets.append({"id": c["id"], "title": c["name"], "description": c.get("desc", "")[:300], "url": c.get("url", "")})
                    break
                except Exception:
                    pass
            elif provider == "jira" and acct_provider == "jira" and acct.get("email") and acct.get("api_token"):
                try:
                    import requests
                    from requests.auth import HTTPBasicAuth
                    domain = acct.get("domain") or ""
                    if not domain:
                        server_url = (acct.get("server_url") or "").strip().rstrip("/")
                        if server_url:
                            domain = server_url.replace("https://", "").replace("http://", "").split("/")[0]
                    if domain:
                        resp = requests.get(
                            f"https://{domain}/rest/agile/1.0/board/{board_id}/issue",
                            auth=HTTPBasicAuth(acct["email"], acct["api_token"]),
                            headers={"Accept": "application/json"},
                            params={"maxResults": 50}, timeout=10,
                        )
                        if resp.status_code == 200:
                            for issue in resp.json().get("issues", []):
                                fields = issue.get("fields", {})
                                tickets.append({
                                    "id": issue["key"],
                                    "title": fields.get("summary", ""),
                                    "description": (str(fields.get("description", "")) or "")[:300],
                                    "status": fields.get("status", {}).get("name", ""),
                                    "url": f"https://{domain}/browse/{issue['key']}",
                                })
                    break
                except Exception:
                    pass
        return tickets

    def _action_list_lanes(self, board_id=None, board_name=None) -> str:
        board = self._find_board(board_id, board_name)
        if not board:
            return voice_then_reference(
                "I could not find that board.",
                "Board not found. Use action='list_boards' to see available boards.",
            )
        lanes = self._get_lanes(board["id"])
        names = [l["name"] for l in lanes]
        ref = f"Lanes in '{board['name']}': {', '.join(names)}"
        spoken = f"Here are the lanes on {board['name']}."
        return voice_then_reference(spoken, ref)

    def _action_create_ticket(self, text="", board_name="", board_id=None,
                               lane_name="", title="", description="",
                               priority="medium",
                               linked_project_id=None, linked_workflow_id=None,
                               send_to_cli=False, complexity="",
                               source_provider="", source_external_id="",
                               source_thread_id="", source_contact="",
                               source_url="", source_label="", project_name="") -> str:
        from distr.core.work_intake.service import current_request_source, request_precondition_error, record_ticket_request
        chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
        with self._get_session() as db:
            source = current_request_source(chat_id, session=db)
        error = request_precondition_error(source.get("source_request_quote"), source.get("source_turn_id"))
        if error:
            return voice_then_reference("Please confirm the original request before I create that ticket.", error)
        from distr.core.project_routing import infer_ticket_project
        with self._get_session() as db:
            from distr.core.db.kanban import KanbanBoard
            default_board = db.get(KanbanBoard, int(board_id)) if board_id else None
            routing = infer_ticket_project(db, "\n".join((text, title, description, board_name)),
                explicit=project_name or linked_project_id, source_chat_id=self._source_chat_id_for_new_ticket(),
                current_project_id=default_board.default_project_id if default_board else None)
            if routing["project_id"] is not None:
                linked_project_id = routing["project_id"]
                from distr.core.db.projects import Project
                from distr.core.db.kanban import KanbanBoard
                project = db.get(Project, linked_project_id)
                target = db.get(KanbanBoard, project.kanban_board_id) if project.kanban_board_id else None
                if target is None:
                    target = db.query(KanbanBoard).filter_by(default_project_id=linked_project_id, archived=False).first()
                if target is not None:
                    board_id, board_name = target.id, target.name
        remote_provider = self._remote_provider_from_request(text, board_name)
        if remote_provider:
            external_board, external_boards = self._find_external_board(
                remote_provider,
                board_id=board_id,
                board_name=board_name,
                text=text,
            )
            if not external_board:
                if external_boards:
                    board_list = ", ".join(
                        f"'{b.get('name')}' (ID {b.get('id')}){self._format_jira_project_suffix(b)}"
                        for b in external_boards[:25]
                    )
                    return voice_then_reference(
                        f"Tell me which {remote_provider.title()} board to use.",
                        f"Available {remote_provider.title()} boards: {board_list}",
                    )
                return voice_then_reference(
                    f"I could not find any connected {remote_provider.title()} boards.",
                    f"No {remote_provider.title()} boards are available. Check the account connection in Settings.",
                )
            return self._create_external_ticket(
                remote_provider,
                external_board,
                text=text,
                lane_name=lane_name,
                title=title,
                description=description,
                priority=priority,
            )

        # Resolve board
        board = self._find_board(board_id, board_name)
        if routing["project_id"] is not None and (not board or board.get("default_project_id") != routing["project_id"]):
            return voice_then_reference(
                "Which board should I use for the requested project?",
                "Project routing needs review: no matching board for the inferred project.",
            )
        if not board:
            # Try to extract board name from text
            boards = self._all_boards()
            if boards:
                text_lower = (text or "").lower()
                for b in boards:
                    if b["name"].lower() in text_lower:
                        board = b
                        break
            if not board:
                if len(boards) == 1:
                    board = boards[0]
                elif len(boards) > 1:
                    board_list = ", ".join(f"'{b['name']}' (ID {b['id']})" for b in boards)
                    ref = f"There are multiple boards. Please specify which one: {board_list}"
                    spoken = "You have several boards; tell me which one to use."
                    return voice_then_reference(spoken, ref)
                else:
                    return voice_then_reference(
                        "There are no boards yet; create one first from the Board view or ask me to set one up.",
                        "No boards found. Create one first with action='create_board'.",
                    )

        # Resolve lane. When a board has an agent source lane, new tickets should
        # land where that board expects execution work to begin.
        if not lane_name:
            lane_name = board.get("agent_source_lane") or ""
        lane = self._find_lane(board["id"], lane_name)
        if not lane:
            return voice_then_reference(
                "That board has no lanes configured yet.",
                f"No lanes found in board '{board['name']}'.",
            )

        # Gather conversation context for rich ticket content
        conv_files = []
        if not title and not description:
            conv_text, conv_files = self._get_conversation_context(max_messages=10)
            raw = text
            if conv_text:
                raw = f"User instruction: {text}\n\nRecent conversation:\n{conv_text}"
            summary = self._summarise_for_ticket(raw)

            # Bulk mode — summary is a list of dicts
            if isinstance(summary, list):
                return self._create_bulk_tickets(
                    board, lane, summary, conv_files,
                    linked_project_id, linked_workflow_id, source=source,
                )

            title = summary["title"]
            description = summary["description"]
        elif not title:
            title = description[:80]
        elif not description:
            description = text or title

        title = _sanitize_ticket_title(title or "") or "New Ticket"
        if is_weak_ticket_title(title):
            draft = draft_ticket_from_request(f"{text}\n\n{description}")
            title = _sanitize_ticket_title(draft.title) or "New Ticket"
            if not description or is_weak_ticket_title(description):
                description = draft.description

        # Create the ticket in DB
        description, skill_recommendations = _append_recommended_skills(title, description, text)

        from distr.core.db.kanban import KanbanTicket, KanbanLane, KanbanBoard as KB
        with self._get_session() as s:
            lane_obj = orm_get_by_id(s, KanbanLane, lane["id"])
            max_pos = max([t.position for t in lane_obj.tickets], default=-1) if lane_obj else -1

            # Check if board has a default project
            board_obj = orm_get_by_id(s, KB, board["id"])
            effective_project_id = linked_project_id or (board_obj.default_project_id if board_obj else None)
            effective_workflow_id = linked_workflow_id or (board_obj.default_workflow_id if board_obj else None)
            effective_action_id = board_obj.default_action_id if board_obj else None
            effective_send_to_cli = send_to_cli or (board_obj.send_to_cli if board_obj else False)
            if effective_send_to_cli:
                effective_workflow_id = None  # CLI and workflow are mutually exclusive
                effective_action_id = None

            ticket = KanbanTicket(
                lane_id=lane["id"],
                title=title,
                description=description,
                priority=priority or "medium",
                complexity=resolve_ticket_complexity(title, description, requested=complexity, file_count=len(conv_files)),
                position=max_pos + 1,
                linked_project_id=effective_project_id,
                linked_workflow_id=effective_workflow_id,
                linked_action_id=effective_action_id,
                send_to_cli=effective_send_to_cli,
                source_chat_id=self._source_chat_id_for_new_ticket(project_id=effective_project_id),
                source_provider=normalize_source_provider(source_provider) or "manual",
                source_external_id=source_external_id or None,
                source_thread_id=source_thread_id or None,
                source_contact=source_contact or None,
                source_url=source_url or None,
                source_label=source_label or None,
            )
            record_ticket_request(ticket, source["source_request_quote"], source["source_turn_id"])
            s.add(ticket)
            s.flush()
            ticket_id = ticket.id

        self._last_ticket_id = ticket_id
        self._last_board_id = board["id"]

        # Auto-attach files found in conversation
        attached = []
        for fp in conv_files:
            name = self._attach_file_to_ticket(ticket_id, fp)
            if name:
                attached.append(name)

        result = f"Created ticket '{title}' in board '{board['name']}', lane '{lane['name']}' (ID {ticket_id})"
        if attached:
            result += f". Attached {len(attached)} file(s): {', '.join(attached)}"
        if skill_recommendations:
            result += ". Recommended skills: " + ", ".join(rec.name for rec in skill_recommendations)
        logger.info("KanbanTicketTool: %s", result)
        spoken = f"I added a ticket called {title} on {board['name']}."
        if attached:
            spoken += " I also attached files from our conversation."
        return voice_then_reference(spoken, result + ("\n" + routing["warning"] if routing["flagged"] else ""))

    def _create_bulk_tickets(self, board, lane, tickets_data, conv_files,
                              linked_project_id, linked_workflow_id, *, source=None):
        """Create multiple tickets from a list of {title, description, priority} dicts."""
        from distr.core.db.kanban import KanbanTicket, KanbanLane, KanbanBoard as KB

        from distr.core.work_intake.service import record_ticket_request
        created = []
        with self._get_session() as s:
            lane_obj = orm_get_by_id(s, KanbanLane, lane["id"])
            max_pos = max([t.position for t in lane_obj.tickets], default=-1) if lane_obj else -1
            board_obj = orm_get_by_id(s, KB, board["id"])
            effective_project_id = linked_project_id or (board_obj.default_project_id if board_obj else None)
            effective_workflow_id = linked_workflow_id or (board_obj.default_workflow_id if board_obj else None)
            effective_action_id = board_obj.default_action_id if board_obj else None
            effective_send_to_cli = board_obj.send_to_cli if board_obj else False
            if effective_send_to_cli:
                effective_workflow_id = None
                effective_action_id = None

            for item in tickets_data:
                if not isinstance(item, dict):
                    continue
                t_title = _sanitize_ticket_title((item.get("title") or "Untitled")[:200])
                t_desc = (item.get("description") or "")[:2000]
                t_desc, _skill_recs = _append_recommended_skills(t_title, t_desc, "")
                t_priority = item.get("priority", "medium")
                if t_priority not in ("low", "medium", "high", "critical"):
                    t_priority = "medium"
                max_pos += 1
                ticket = KanbanTicket(
                    lane_id=lane["id"], title=t_title, description=t_desc,
                    priority=t_priority, position=max_pos,
                    complexity=infer_ticket_complexity(t_title, t_desc),
                    linked_project_id=effective_project_id,
                    linked_workflow_id=effective_workflow_id,
                    linked_action_id=effective_action_id,
                    send_to_cli=effective_send_to_cli,
                    source_chat_id=self._source_chat_id_for_new_ticket(),
                )
                record_ticket_request(ticket, (source or {}).get("source_request_quote"), (source or {}).get("source_turn_id"))
                s.add(ticket)
                s.flush()
                created.append({"id": ticket.id, "title": t_title})

                # Attach conversation files to first ticket only
                if conv_files and len(created) == 1:
                    for fp in conv_files:
                        self._attach_file_to_ticket(ticket.id, fp)

        self._last_board_id = board["id"]
        if created:
            self._last_ticket_id = created[-1]["id"]

        titles = [f"#{c['id']} {c['title']}" for c in created]
        ref = f"Created {len(created)} ticket(s) in board '{board['name']}', lane '{lane['name']}':\n" + "\n".join(titles)
        spoken = f"I created {len(created)} tickets on {board['name']} in the {lane['name']} lane."
        return voice_then_reference(spoken, ref)

    def _action_create_ticket_batch(
        self,
        *,
        tickets: List[dict],
        board_name: str = "",
        board_id: Optional[int] = None,
        lane_name: str = "",
        linked_project_id: Optional[int] = None,
        linked_workflow_id: Optional[int] = None,
        skip_existing_titles: bool = True,
    ) -> str:
        """Create a verified, retry-safe batch without one tool round per ticket."""
        from distr.core.work_intake.service import current_request_source, request_precondition_error, record_ticket_request
        chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
        with self._get_session() as db:
            source = current_request_source(chat_id, session=db)
        error = request_precondition_error(source.get("source_request_quote"), source.get("source_turn_id"))
        if error:
            return voice_then_reference("Please confirm the original request before I create tickets.", error)
        if not tickets:
            return voice_then_reference("Give me the tickets to add.", "No ticket drafts supplied.")
        if len(tickets) > 25:
            return voice_then_reference("That batch is too large.", "A ticket batch may contain at most 25 items.")

        board = self._find_board(board_id, board_name)
        if not board:
            return voice_then_reference("I could not find that board.", "Board not found.")
        lane_name = lane_name or board.get("agent_source_lane") or ""
        lane = self._find_lane(board["id"], lane_name)
        if not lane:
            return voice_then_reference("That board has no usable backlog lane.", f"No lane found in board '{board['name']}'.")

        from distr.core.db.kanban import KanbanBoard as KB, KanbanLane, KanbanTicket
        created: List[dict] = []
        skipped: List[str] = []
        with self._get_session() as s:
            lane_obj = orm_get_by_id(s, KanbanLane, lane["id"])
            board_obj = orm_get_by_id(s, KB, board["id"])
            max_pos = max((ticket.position for ticket in lane_obj.tickets), default=-1) if lane_obj else -1
            existing = {
                (row.title or "").strip().casefold()
                for row in s.query(KanbanTicket).join(KanbanLane).filter(KanbanLane.board_id == board["id"]).all()
            }
            effective_project_id = linked_project_id or (board_obj.default_project_id if board_obj else None)
            effective_workflow_id = linked_workflow_id or (board_obj.default_workflow_id if board_obj else None)
            effective_action_id = board_obj.default_action_id if board_obj else None
            effective_send_to_cli = bool(board_obj.send_to_cli) if board_obj else False
            if effective_send_to_cli:
                effective_workflow_id = None
                effective_action_id = None

            for raw in tickets:
                item = raw.model_dump() if hasattr(raw, "model_dump") else dict(raw)
                title = _sanitize_ticket_title(str(item.get("title") or ""))
                description = str(item.get("description") or "").strip()
                if not title or not description:
                    raise ValueError("Every batch ticket requires a title and self-contained description")
                title_key = title.casefold()
                if skip_existing_titles and title_key in existing:
                    skipped.append(title)
                    continue
                priority = str(item.get("priority") or "medium").lower()
                if priority not in ("low", "medium", "high", "critical"):
                    priority = "medium"
                requested_complexity = str(item.get("complexity") or "auto")
                description, _ = _append_recommended_skills(title, description, "")
                max_pos += 1
                ticket = KanbanTicket(
                    lane_id=lane["id"],
                    title=title,
                    description=description,
                    priority=priority,
                    complexity=resolve_ticket_complexity(title, description, requested=requested_complexity, file_count=0),
                    position=max_pos,
                    linked_project_id=effective_project_id,
                    linked_workflow_id=effective_workflow_id,
                    linked_action_id=effective_action_id,
                    send_to_cli=effective_send_to_cli,
                    source_chat_id=self._source_chat_id_for_new_ticket(),
                    source_provider="manual",
                    parent_ticket_id=int(item.get("parent_ticket_id") or 0) or None,
                )
                record_ticket_request(ticket, (source or {}).get("source_request_quote"), (source or {}).get("source_turn_id"))
                s.add(ticket)
                s.flush()
                existing.add(title_key)
                created.append({"id": ticket.id, "title": title})

        if created:
            self._last_ticket_id = created[-1]["id"]
            self._last_board_id = board["id"]
        lines = [f"#{item['id']} {item['title']}" for item in created]
        if skipped:
            lines.append("Skipped existing titles: " + "; ".join(skipped))
        reference = (
            f"Batch verified: created {len(created)} ticket(s) in board '{board['name']}', lane '{lane['name']}'.\n"
            + "\n".join(lines)
        )
        spoken = f"I verified the ticket batch. I created {len(created)} new tickets"
        if skipped:
            spoken += f" and skipped {len(skipped)} that already existed"
        return voice_then_reference(spoken + ".", reference)

    def _action_list_tickets(self, board_id=None, board_name=None, lane_name=None) -> str:
        board = self._find_board(board_id, board_name)
        if not board:
            return voice_then_reference(
                "I could not find that board.",
                "Board not found.",
            )
        from distr.core.db.kanban import KanbanTicket, KanbanLane
        with self._get_session() as s:
            query = s.query(KanbanTicket).join(KanbanLane).filter(KanbanLane.board_id == board["id"])
            query = query.filter(KanbanTicket.merged_into_ticket_id.is_(None))
            if lane_name:
                query = query.filter(KanbanLane.name.ilike(f"%{lane_name}%"))
            tickets = query.order_by(KanbanLane.position, KanbanTicket.position).all()
            if not tickets:
                return voice_then_reference(
                    f"There are no tickets on {board['name']} right now.",
                    f"No tickets in board '{board['name']}'.",
                )
            lines = []
            for t in tickets:
                lane_n = t.lane.name if t.lane else "?"
                files_count = len(t.files) if t.files else 0
                extra = f" ({files_count} files)" if files_count else ""
                lines.append(f"[{lane_n}] #{t.id} {t.title} ({t.priority}){extra}")
            ref = f"Tickets in '{board['name']}':\n" + "\n".join(lines)
            spoken = f"I listed the tickets on {board['name']}; lanes and priorities are below."
            return voice_then_reference(spoken, ref)

    def _action_get_ticket(self, ticket_id) -> str:
        if not ticket_id:
            return voice_then_reference(
                "I need a ticket number to open that.",
                "No ticket ID provided.",
            )
        from distr.core.db.kanban import KanbanTicket
        with self._get_session() as s:
            t = orm_get_by_id(s, KanbanTicket, ticket_id)
            if not t:
                return voice_then_reference(
                    "I could not find that ticket.",
                    f"Ticket #{ticket_id} not found.",
                )
            parts = self._ticket_detail_parts(t)
            merged_into = getattr(t, "merged_into_ticket_id", None)
            if merged_into:
                parts.insert(0, f"Merged into #{int(merged_into)} (archived, not deleted).")
            ref = "\n".join(parts)
            spoken_title = t.title
            merged_into_id = int(merged_into) if merged_into else 0
        if merged_into_id:
            return voice_then_reference(
                f"Ticket {spoken_title} was merged into ticket {merged_into_id}.",
                ref,
            )
        return voice_then_reference(f"Opened ticket {spoken_title}.", ref)

    def _action_discuss_ticket(
        self,
        ticket_id: int = 0,
        text: str = "",
        external_issue_key: str = "",
    ) -> str:
        """Load full ticket context for conversational exploration (not send_to_project)."""
        tid = int(ticket_id or 0)
        ext = (external_issue_key or "").strip()
        txt = text or ""
        resolved: int = 0

        if tid:
            resolved = tid
        elif ext:
            found = self._find_ticket_id_by_external_key(ext)
            if not found:
                return self._discuss_ticket_no_local_shadow_for_key(ext)
            resolved = found
        else:
            jk = self._parse_jira_key_from_text(txt)
            if jk:
                found = self._find_ticket_id_by_external_key(jk)
                if not found:
                    return self._discuss_ticket_no_local_shadow_for_key(jk)
                resolved = found
            else:
                nid = self._parse_numeric_ticket_id_from_text(txt)
                if nid:
                    resolved = nid
                elif self._last_ticket_id:
                    resolved = int(self._last_ticket_id)
                else:
                    return voice_then_reference(
                        "I need a ticket number, a Jira-style key on the board, or a ticket we touched earlier in this chat.",
                        "discuss_ticket: pass ticket_id, external_issue_key, or text with #42 / PROJ-123; or create/list a ticket first.",
                    )

        from distr.core.db.kanban import KanbanTicket

        with self._get_session() as s:
            t = orm_get_by_id(s, KanbanTicket, resolved)
            if not t:
                return voice_then_reference(
                    "I could not find that ticket.",
                    f"Ticket #{resolved} not found.",
                )
            self._last_ticket_id = t.id
            ref_body = "\n".join(self._ticket_detail_parts(t))
            spoken_title = t.title

        preamble = (
            "[Ticket discussion mode — loaded via discuss_ticket]\n"
            "The user wants to explore this ticket in conversation (scope, risks, next steps).\n"
            "Briefly acknowledge the ticket, ask a few focused questions if helpful, and do not "
            "send_to_project, move_ticket, or attach files unless they explicitly ask.\n"
            "---\n"
        )
        return voice_then_reference(
            f"I loaded {spoken_title} for discussion.",
            preamble + ref_body,
        )

    def _action_update_ticket(self, ticket_id, title="", description="",
                               priority="", lane_name="",
                               linked_project_id=None, linked_workflow_id=None,
                               send_to_cli=False, complexity="") -> str:
        if not ticket_id:
            return voice_then_reference(
                "I need a ticket number to update that.",
                "No ticket ID provided.",
            )
        from distr.core.kanban.lane_history import is_complete_lane_name, record_lane_change
        from distr.core.db.kanban import KanbanTicket

        if is_complete_lane_name(lane_name):
            return _human_acceptance_required()
        moved_on_board = None
        with self._get_session() as s:
            t = orm_get_by_id(s, KanbanTicket, ticket_id)
            if not t:
                return voice_then_reference(
                    "I could not find that ticket.",
                    f"Ticket #{ticket_id} not found.",
                )
            old_lane = t.lane
            new_lane = resolve_lane_on_board(s, old_lane.board_id, lane_name) if lane_name and old_lane else None
            if lane_name and not new_lane:
                return voice_then_reference(
                    "That destination lane did not match any lane on the ticket's board.",
                    f"Lane '{lane_name}' not found for ticket #{ticket_id}.",
                )
            if new_lane and is_complete_lane_name(new_lane.name):
                return _human_acceptance_required()
            if title:
                t.title = title
            if description:
                t.description = description
            if priority:
                t.priority = priority
            if complexity:
                t.complexity = normalize_ticket_complexity(complexity)
            if linked_project_id:
                t.linked_project_id = linked_project_id
            if send_to_cli:
                t.send_to_cli = True
                t.linked_workflow_id = None  # CLI and workflow are mutually exclusive
            elif linked_workflow_id:
                t.linked_workflow_id = linked_workflow_id
                t.send_to_cli = False
                t.priority = priority
            if new_lane and t.lane_id != new_lane.id:
                record_lane_change(
                    s, int(t.id), from_lane=old_lane.name, to_lane=new_lane.name,
                    actor="tool", reason="tool_update", source="kanban_ticket_tool", publish_change=False,
                )
                t.lane_id = new_lane.id
                moved_on_board = new_lane.board_id
        if moved_on_board is not None:
            self._publish_ticket_move(ticket_id, moved_on_board, moved_on_board)
        else:
            # A non-lane edit (title, description, priority, workflow link) still
            # changes the card on any open board, so refresh it too.
            self._publish_ticket_changed(ticket_id)
        return voice_then_reference("I saved those ticket changes.", f"Updated ticket #{ticket_id}")

    def _action_attach_file(self, ticket_id, file_path) -> str:
        if not ticket_id:
            return voice_then_reference(
                "I need a ticket number to attach a file.",
                "No ticket ID provided.",
            )
        if not file_path or not os.path.isfile(file_path):
            return voice_then_reference(
                "That file path does not exist or is not readable.",
                f"File not found: {file_path}",
            )
        name = self._attach_file_to_ticket(ticket_id, file_path)
        if name:
            return voice_then_reference(f"I attached {name} to that ticket.", f"Attached '{name}' to ticket #{ticket_id}")
        return voice_then_reference("I could not attach that file.", "Failed to attach file.")

    def _action_add_todo(self, ticket_id, text) -> str:
        if not ticket_id:
            return voice_then_reference(
                "I need a ticket number to add a checklist item.",
                "No ticket ID provided.",
            )
        if not text:
            return voice_then_reference(
                "Say what you want on the checklist.",
                "No todo text provided.",
            )
        from distr.core.db.kanban import KanbanTicket, KanbanTicketTodo
        with self._get_session() as s:
            t = orm_get_by_id(s, KanbanTicket, ticket_id)
            if not t:
                return voice_then_reference(
                    "I could not find that ticket.",
                    f"Ticket #{ticket_id} not found.",
                )
            max_pos = max([td.position for td in t.todos], default=-1) if t.todos else -1
            todo = KanbanTicketTodo(ticket_id=ticket_id, text=text, position=max_pos + 1)
            s.add(todo)
        return voice_then_reference(
            "I added that checklist item to the ticket.",
            f"Added todo to ticket #{ticket_id}",
        )

    def _action_add_link(self, ticket_id, title, url) -> str:
        if not ticket_id:
            return voice_then_reference(
                "I need a ticket number to save a link.",
                "No ticket ID provided.",
            )
        if not url:
            return voice_then_reference(
                "I need a URL to attach.",
                "No URL provided.",
            )
        from distr.core.db.kanban import KanbanTicket, KanbanTicketLink
        with self._get_session() as s:
            t = orm_get_by_id(s, KanbanTicket, ticket_id)
            if not t:
                return voice_then_reference(
                    "I could not find that ticket.",
                    f"Ticket #{ticket_id} not found.",
                )
            link = KanbanTicketLink(ticket_id=ticket_id, title=title or url, url=url)
            s.add(link)
        return voice_then_reference(
            "I saved that link on the ticket.",
            f"Added link to ticket #{ticket_id}",
        )

    # ── Board CRUD ────────────────────────────────────────────────────────

    def _action_create_board(self, name: str) -> str:
        if not name or not name.strip():
            return voice_then_reference(
                "Say what you want the new board to be called.",
                "Board name is required.",
            )
        from distr.core.db.kanban import KanbanBoard, KanbanLane
        default_lanes = list(DELIVERY_LANES)
        with self._get_session() as s:
            board = KanbanBoard(name=name.strip(), source="database")
            s.add(board)
            s.flush()
            ensure_delivery_lanes(s, board.id)
            s.flush()
            board_id = board.id
        self._last_board_id = board_id
        ref = f"Created board '{name.strip()}' (ID {board_id}) with lanes: {', '.join(default_lanes)}"
        spoken = f"I created a board called {name.strip()} with the usual lanes."
        return voice_then_reference(spoken, ref)

    def _action_delete_board(self, board_id=None, board_name=None) -> str:
        board = self._find_board(board_id, board_name)
        if not board:
            return voice_then_reference(
                "I could not find that board.",
                "Board not found.",
            )
        from distr.core.db.kanban import KanbanBoard
        with self._get_session() as s:
            b = orm_get_by_id(s, KanbanBoard, board["id"])
            if not b:
                return voice_then_reference(
                    "I could not find that board.",
                    "Board not found.",
                )
            name = b.name
            s.delete(b)
        return voice_then_reference(f"I removed the board {name} and everything on it.", f"Deleted board '{name}' and all its tickets")

    def _action_update_board(
        self,
        board_id=None,
        board_name=None,
        *,
        name: Optional[str] = None,
        description: Optional[str] = None,
        default_project_id: Optional[int] = None,
    ) -> str:
        board = self._find_board(board_id, board_name)
        if not board:
            return voice_then_reference("I could not find that board.", "Board not found.")
        from distr.core.db.kanban import KanbanBoard

        with self._get_session() as session:
            row = orm_get_by_id(session, KanbanBoard, board["id"])
            if not row:
                return voice_then_reference("I could not find that board.", "Board not found.")
            if name is not None and str(name).strip():
                row.name = str(name).strip()
            if description is not None:
                row.description = str(description).strip()
            if default_project_id is not None:
                row.default_project_id = int(default_project_id)
            updated = {
                "id": int(row.id),
                "name": row.name,
                "description": row.description or "",
                "default_project_id": row.default_project_id,
            }
        return voice_then_reference(
            f"I updated the board {updated['name']}.",
            f"Updated board: {json.dumps(updated, ensure_ascii=False)}",
        )

    # ── Ticket delete & move ──────────────────────────────────────────────

    def _action_delete_ticket(self, ticket_id) -> str:
        if not ticket_id:
            return voice_then_reference(
                "I need a ticket number to delete that.",
                "No ticket ID provided.",
            )
        from distr.core.db.kanban import KanbanTicket
        with self._get_session() as s:
            t = orm_get_by_id(s, KanbanTicket, ticket_id)
            if not t:
                return voice_then_reference(
                    "I could not find that ticket.",
                    f"Ticket #{ticket_id} not found.",
                )
            title = t.title
            s.delete(t)
        return voice_then_reference(f"I deleted that ticket: {title}.", f"Deleted ticket #{ticket_id} ('{title}')")

    def _action_merge_ticket(
        self,
        keep_id=0,
        duplicate_id=0,
        allow_cross_project: bool = False,
        text: str = "",
    ) -> str:
        """Copy a duplicate ticket into a kept ticket and archive the duplicate."""
        import re
        from distr.core.kanban.ticket_merge import TicketMergeError, merge_ticket

        keep = int(keep_id or 0)
        duplicate = int(duplicate_id or 0)
        if (not keep or not duplicate) and text:
            match = re.search(
                r"merge\s+(?:ticket\s+)?#?(?P<dup>\d+)\s+into\s+(?:ticket\s+)?#?(?P<keep>\d+)",
                text,
                re.IGNORECASE,
            )
            if match:
                duplicate = duplicate or int(match.group("dup"))
                keep = keep or int(match.group("keep"))
        try:
            with self._get_session() as s:
                result = merge_ticket(
                    s,
                    keep,
                    duplicate,
                    allow_cross_project=bool(allow_cross_project),
                    actor="tool",
                )
        except TicketMergeError as exc:
            return voice_then_reference(exc.message, f"{exc.code}: {exc.message}")
        except Exception as exc:
            return voice_then_reference(
                "I could not merge those tickets.",
                f"merge_ticket failed: {exc}",
            )
        keep_id = result["keep_id"]
        duplicate_id = result["duplicate_id"]
        if result.get("already_merged"):
            spoken = f"Those tickets are already merged: #{duplicate_id} is archived into #{keep_id}."
            return voice_then_reference(
                spoken,
                f"Already merged ticket #{duplicate_id} into #{keep_id}.",
            )
        copied = result.get("copied") or {}
        parts = []
        if copied.get("description") or copied.get("notes"):
            parts.append("notes")
        if copied.get("links"):
            parts.append(f"{copied['links']} link(s)")
        if copied.get("files"):
            parts.append(f"{copied['files']} attachment(s)")
        if copied.get("todos"):
            parts.append(f"{copied['todos']} checklist item(s)")
        detail = (" including " + ", ".join(parts)) if parts else ""
        spoken = f"I merged ticket {duplicate_id} into {keep_id} and archived the duplicate."
        return voice_then_reference(
            spoken,
            f"Merged ticket #{duplicate_id} into #{keep_id}{detail}. "
            f"The duplicate is archived with a 'Merged into #{keep_id}' note.",
        )

    def _publish_ticket_move(self, ticket_id: int, source_board_id: int, target_board_id: int):
        data = {
            "ticket_id": ticket_id,
            "source_board_id": source_board_id,
            "target_board_id": target_board_id,
        }
        if self.event_queue is not None:
            try:
                self.event_queue.put(("kanban_ticket_moved", data), block=False)
                return
            except Exception:
                logger.debug("Could not relay committed ticket move", exc_info=True)
        from distr.core.kanban.realtime import publish_ticket_move

        publish_ticket_move(**data)

    def _publish_ticket_changed(self, ticket_id: int) -> None:
        """Refresh the ticket's board after a non-lane edit (status, text, delete)."""
        board_id = None
        try:
            from distr.core.db.kanban import KanbanLane, KanbanTicket

            with self._get_session() as s:
                t = orm_get_by_id(s, KanbanTicket, int(ticket_id))
                if t is not None and t.lane_id:
                    lane = orm_get_by_id(s, KanbanLane, int(t.lane_id))
                    board_id = int(lane.board_id) if lane is not None else None
        except Exception:
            logger.debug("Could not resolve board for ticket %s", ticket_id, exc_info=True)
        if board_id:
            self._publish_ticket_move(int(ticket_id), board_id, board_id)

    def _action_move_ticket(
        self,
        ticket_id,
        lane_name,
        target_board_name: str = "",
        target_board_id: Optional[int] = None,
        board_name: str = "",
        board_id: Optional[int] = None,
        text: str = "",
        reason: str = "",
    ) -> str:
        ticket_id, lane_name = parse_move_ticket_instruction(text, ticket_id, lane_name)
        if ticket_id:
            self._last_ticket_id = ticket_id
        has_board_hint = bool(target_board_name or target_board_id or board_name or board_id or str(text or "").strip())
        if not ticket_id or (not lane_name and not has_board_hint):
            return missing_move_ticket_params_error(ticket_id, lane_name, text)
        from distr.core.kanban.lane_history import is_complete_lane_name, record_lane_change

        if is_complete_lane_name(lane_name):
            return _human_acceptance_required()
        explicit_board_id = target_board_id or board_id
        explicit_board_name = (target_board_name or board_name or "").strip()
        from distr.core.db.kanban import KanbanTicket, KanbanLane
        with self._get_session() as s:
            t = orm_get_by_id(s, KanbanTicket, ticket_id)
            if not t:
                return voice_then_reference(
                    "I could not find that ticket.",
                    f"Ticket #{ticket_id} not found.",
                )
            old_lane = t.lane
            old_board = old_lane.board if old_lane else None
            old_board_id = old_board.id if old_board else None
            if not old_board_id:
                return voice_then_reference(
                    "That ticket is not on a board I can read.",
                    "Cannot determine board for this ticket.",
                )

            target_board = None
            if explicit_board_id:
                from distr.core.db.kanban import KanbanBoard
                target_board = orm_get_by_id(s, KanbanBoard, explicit_board_id)
            elif explicit_board_name:
                target = self._find_board(board_name=explicit_board_name)
                if target:
                    from distr.core.db.kanban import KanbanBoard
                    target_board = orm_get_by_id(s, KanbanBoard, target["id"])
            else:
                from distr.core.db.kanban import KanbanBoard
                text_lower = (text or "").lower()
                text_stripped = re.sub(r"[^a-z0-9]", "", text_lower)
                boards = (
                    s.query(KanbanBoard)
                    .filter(
                        KanbanBoard.source == "database",
                        (KanbanBoard.archived == False) | (KanbanBoard.archived == None),
                    )
                    .all()
                )
                for candidate in boards:
                    if candidate.id == old_board_id:
                        continue
                    name_lower = candidate.name.lower()
                    name_stripped = re.sub(r"[^a-z0-9]", "", name_lower)
                    if name_lower in text_lower or (name_stripped and name_stripped in text_stripped):
                        target_board = candidate
                        break
                if not target_board:
                    target_board = old_board

            if not target_board or target_board.archived or target_board.source != "database":
                return voice_then_reference(
                    "I could not find the destination board.",
                    f"Destination board not found: {explicit_board_name or explicit_board_id}",
                )

            target_board_id = target_board.id
            if not lane_name and target_board_id == old_board_id:
                return missing_move_ticket_params_error(ticket_id, lane_name, text)
            new_lane = None
            if lane_name:
                new_lane = resolve_lane_on_board(s, target_board_id, lane_name)
            elif target_board_id != old_board_id:
                preferred_lane = (getattr(target_board, "agent_source_lane", None) or "").strip()
                if not preferred_lane:
                    try:
                        from distr.core.utils import load_settings_from_db

                        preferred_lane = (load_settings_from_db().get("kanban_agent_source_lane") or "").strip()
                    except Exception:
                        preferred_lane = ""
                if preferred_lane:
                    new_lane = resolve_lane_on_board(s, target_board_id, preferred_lane)
                    if new_lane and is_complete_lane_name(new_lane.name):
                        new_lane = None
                if not new_lane:
                    candidates = (
                        s.query(KanbanLane)
                        .filter_by(board_id=target_board_id)
                        .order_by(KanbanLane.position, KanbanLane.id)
                        .all()
                    )
                    new_lane = next((lane for lane in candidates if not is_complete_lane_name(lane.name)), None)

            if not new_lane:
                lanes = s.query(KanbanLane).filter_by(board_id=target_board_id).order_by(KanbanLane.position).all()
                available = ", ".join(l.name for l in lanes)
                return voice_then_reference(
                    "That destination lane did not match any lane on that board.",
                    f"Lane '{lane_name}' not found on board '{target_board.name}'. Available: {available}",
                )
            if is_complete_lane_name(new_lane.name):
                return _human_acceptance_required()

            if old_board and target_board_id != old_board_id:
                if not t.linked_project_id or t.linked_project_id == old_board.default_project_id:
                    t.linked_project_id = target_board.default_project_id
                if not t.linked_workflow_id or t.linked_workflow_id == old_board.default_workflow_id:
                    t.linked_workflow_id = target_board.default_workflow_id
                if not t.linked_action_id or t.linked_action_id == old_board.default_action_id:
                    t.linked_action_id = target_board.default_action_id
                if bool(t.send_to_cli) == bool(old_board.send_to_cli):
                    t.send_to_cli = bool(target_board.send_to_cli)

            lane_positions = [
                row[0] for row in s.query(KanbanTicket.position).filter(KanbanTicket.lane_id == new_lane.id).all()
                if row[0] is not None
            ]
            max_pos = max(lane_positions, default=-1)
            old_lane_name = old_lane.name if old_lane else "unknown"
            if int(t.lane_id or 0) != int(new_lane.id):
                record_lane_change(
                    s, int(t.id),
                    from_lane=old_lane_name if old_lane else None, to_lane=new_lane.name,
                    actor="tool", reason=(reason or "").strip() or "tool_move", source="kanban_ticket_tool", publish_change=False,
                )
            t.lane_id = new_lane.id
            t.position = max_pos + 1
            t.modified_date = datetime.utcnow()
            old_board_name = old_board.name if old_board else "unknown"
            moved_lane_name = new_lane.name
            moved_board_name = target_board.name
        self._publish_ticket_move(ticket_id, old_board_id, target_board_id)
        from distr.core.kanban.ticket_work_thread import apply_ticket_lane_time

        apply_ticket_lane_time(ticket_id, moved_lane_name)
        return voice_then_reference(
            f"I moved that ticket to {moved_board_name}, in {moved_lane_name}.",
            (
                f"Moved ticket #{ticket_id} from '{old_board_name}' / '{old_lane_name}' "
                f"to '{moved_board_name}' / '{moved_lane_name}'."
            ),
        )

    # ── Sub-resource deletes ──────────────────────────────────────────────

    def _action_delete_file(self, ticket_id, filename) -> str:
        if not ticket_id:
            return voice_then_reference(
                "I need a ticket number to remove an attachment.",
                "No ticket ID provided.",
            )
        if not filename:
            return voice_then_reference(
                "Say which filename to remove.",
                "No filename provided.",
            )
        from distr.core.db.kanban import KanbanTicketFile
        with self._get_session() as s:
            f = s.query(KanbanTicketFile).filter_by(ticket_id=ticket_id).filter(
                KanbanTicketFile.filename.ilike(f"%{filename}%")
            ).first()
            if not f:
                return voice_then_reference(
                    "That attachment was not on the ticket.",
                    f"File '{filename}' not found on ticket #{ticket_id}.",
                )
            name = f.filename
            # Remove physical file
            try:
                if os.path.exists(f.file_path):
                    os.remove(f.file_path)
            except Exception:
                pass
            s.delete(f)
        return voice_then_reference(
            f"I removed {name} from the ticket.",
            f"Removed file '{name}' from ticket #{ticket_id}",
        )

    def _action_toggle_todo(self, ticket_id, todo_text) -> str:
        if not ticket_id:
            return voice_then_reference(
                "I need a ticket number for that checklist change.",
                "No ticket ID provided.",
            )
        if not todo_text:
            return voice_then_reference(
                "Say which checklist line to toggle.",
                "No todo text provided.",
            )
        from distr.core.db.kanban import KanbanTicketTodo
        with self._get_session() as s:
            todo = s.query(KanbanTicketTodo).filter_by(ticket_id=ticket_id).filter(
                KanbanTicketTodo.text.ilike(f"%{todo_text}%")
            ).first()
            if not todo:
                return voice_then_reference(
                    "I could not find a checklist line that matched what you said.",
                    f"Todo matching '{todo_text}' not found on ticket #{ticket_id}.",
                )
            todo.done = not todo.done
            status = "done" if todo.done else "not done"
        return voice_then_reference(
            f"I flipped that checklist item to {status}.",
            f"Toggled todo to {status} on ticket #{ticket_id}",
        )

    def _action_delete_todo(self, ticket_id, todo_text) -> str:
        if not ticket_id:
            return voice_then_reference(
                "I need a ticket number to remove a checklist line.",
                "No ticket ID provided.",
            )
        if not todo_text:
            return voice_then_reference(
                "Say which checklist line to remove.",
                "No todo text provided.",
            )
        from distr.core.db.kanban import KanbanTicketTodo
        with self._get_session() as s:
            todo = s.query(KanbanTicketTodo).filter_by(ticket_id=ticket_id).filter(
                KanbanTicketTodo.text.ilike(f"%{todo_text}%")
            ).first()
            if not todo:
                return voice_then_reference(
                    "I could not find a checklist line that matched what you said.",
                    f"Todo matching '{todo_text}' not found on ticket #{ticket_id}.",
                )
            s.delete(todo)
        return voice_then_reference(
            "I removed that checklist line from the ticket.",
            f"Removed todo from ticket #{ticket_id}",
        )

    def _action_delete_link(self, ticket_id, url) -> str:
        if not ticket_id:
            return voice_then_reference(
                "I need a ticket number to remove a link.",
                "No ticket ID provided.",
            )
        if not url:
            return voice_then_reference(
                "Say which link to remove.",
                "No URL provided.",
            )
        from distr.core.db.kanban import KanbanTicketLink
        with self._get_session() as s:
            link = s.query(KanbanTicketLink).filter_by(ticket_id=ticket_id).filter(
                KanbanTicketLink.url.ilike(f"%{url}%")
            ).first()
            if not link:
                return voice_then_reference(
                    "I could not find a link on that ticket that matched.",
                    f"Link matching '{url}' not found on ticket #{ticket_id}.",
                )
            s.delete(link)
        return voice_then_reference(
            "I removed that link from the ticket.",
            f"Removed link from ticket #{ticket_id}",
        )

    # ── Send to project ───────────────────────────────────────────────────

    def _action_send_to_project(self, ticket_id) -> str:
        if not ticket_id:
            return voice_then_reference(
                "I need a ticket number to export that.",
                "No ticket ID provided.",
            )
        logger.info("send_to_project tool: begin ticket_id=%s", ticket_id)
        from distr.core.db.kanban import KanbanTicket, KanbanBoard as KB
        from distr.core.db.projects import Project

        with self._get_session() as s:
            t = orm_get_by_id(s, KanbanTicket, ticket_id)
            if not t:
                return voice_then_reference(
                    "I could not find that ticket.",
                    f"Ticket #{ticket_id} not found.",
                )

            # Resolve project: ticket-level first, then board-level default
            project_id = t.linked_project_id
            if not project_id and t.lane:
                board = orm_get_by_id(s, KB, t.lane.board_id)
                if board:
                    project_id = board.default_project_id

            if not project_id:
                return voice_then_reference(
                    "Link a project to that ticket or its board before exporting.",
                    "No project linked to this ticket or its board.",
                )

            project = orm_get_by_id(s, Project, project_id)
            if not project:
                return voice_then_reference(
                    "The linked project record is missing.",
                    "Linked project not found.",
                )
            if not project.folder_location:
                return voice_then_reference(
                    f"Set a folder path on project {project.name} first.",
                    f"Project '{project.name}' has no folder location set.",
                )

            proj_root = os.path.abspath(os.path.expanduser(project.folder_location.strip()))
            if not os.path.isdir(proj_root):
                return voice_then_reference(
                    "That project's folder path does not exist on disk or is not a directory.",
                    f"Project folder missing or not a directory: {proj_root!r}",
                )

            tickets_folder = os.path.join(proj_root, ".tickets")
            try:
                os.makedirs(tickets_folder, exist_ok=True)
            except OSError as e:
                logger.exception("send_to_project tool: cannot mkdir %s", tickets_folder)
                return voice_then_reference(
                    "I could not create the .tickets folder under that project path.",
                    f"Cannot create .tickets: {e}",
                )

            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            existing_export = _find_existing_export_for_ticket(tickets_folder, t.id)
            if existing_export:
                ticket_path = existing_export
                logger.info(
                    "send_to_project tool: updating existing export for ticket %s → %s",
                    t.id,
                    ticket_path,
                )
            else:
                ticket_path = os.path.join(tickets_folder, f"ticket_{timestamp}.md")

            preserved_id = _read_yaml_frontmatter_field(ticket_path, "id") if existing_export else None
            export_doc_id = preserved_id if preserved_id else f"ticket_{timestamp}"

            # Build markdown
            todos_md = ""
            if t.todos:
                todos_md = "\n## Checklist\n"
                for td in t.todos:
                    mark = "x" if td.done else " "
                    todos_md += f"- [{mark}] {(td.text or '').strip()}\n"

            links_md = ""
            if t.links:
                links_md = "\n## Links\n"
                for lk in t.links:
                    lt = (lk.title or "").strip() or "link"
                    lu = (lk.url or "").strip()
                    links_md += f"- [{lt}]({lu})\n"

            files_md = ""
            if t.files:
                files_md = "\n## Attached Files\n"
                for fl in t.files:
                    fn = (fl.filename or "").strip() or "file"
                    fp = (fl.file_path or "").strip()
                    files_md += f"- {fn} (`{fp}`)\n"

            try:
                desc_body = _plain_desc_for_ticket_export(t.description or "")
            except Exception as e:
                logger.warning("send_to_project tool: plain description failed: %s", e)
                desc_body = (t.description or "").strip() or "(no description)"

            content = (
                f"---\nid: {_yaml_scalar(export_doc_id)}\ntitle: {_yaml_scalar(t.title or '')}\n"
                f"project: {_yaml_scalar(project.name or '')}\n"
                f"created: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
                f"priority: {_yaml_scalar(t.priority or 'medium')}\nstatus: open\n"
                f"source: kanban_ticket_{t.id}\n---\n\n"
                f"## Description\n{desc_body}\n"
                f"{todos_md}{links_md}{files_md}\n"
                f"## Context\n- **Folder:** `{proj_root}`\n\n"
                f"---\n*Sent from Ticket Board via DecisionsAI*\n"
            )

            try:
                with open(ticket_path, "w", encoding="utf-8") as f:
                    f.write(content)
            except Exception as e:
                logger.exception("send_to_project tool: failed to write %s", ticket_path)
                return voice_then_reference(
                    "Something went wrong writing the ticket file to the project folder.",
                    f"Failed to write ticket file: {e}",
                )

            project_name = project.name

        logger.info(
            "send_to_project tool: ok ticket_id=%s path=%s",
            ticket_id,
            ticket_path,
        )
        ref = f"Sent ticket #{ticket_id} to project '{project_name}' → {ticket_path}"
        spoken = f"I exported that ticket into your {project_name} project folder."
        return voice_then_reference(spoken, ref)

    # ── Open board in browser ─────────────────────────────────────────────

    @staticmethod
    def _ticket_board_path(source: str, board_id, board_url: str = "") -> str:
        """Build a Development Kanban deep link for a local or connected board."""
        src = (source or "database").lower()
        provider = src if src in ("jira", "trello") else "decisions"
        return f"/development/boards/{provider}/{board_id}/kanban/"

    def _resolve_web_base_url(self) -> Optional[str]:
        from distr.core.agent.tools.chat.open_page import OpenPageTool

        return OpenPageTool()._resolve_web_base_url()

    def _open_ticket_board_in_browser(self, source: str, board_id, board_url: str = "") -> Optional[str]:
        base = self._resolve_web_base_url()
        if not base:
            return None
        path = self._ticket_board_path(source, board_id, board_url)
        url = f"{base}{path}"
        webbrowser.open(url)
        logger.info("KanbanTicketTool: opened board URL %s", url)
        return url

    def _infer_board_source_from_text(self, text: str = "", source_provider: str = "") -> str:
        explicit = (source_provider or "").strip().lower()
        if explicit in ("local", "database", "db"):
            return "database"
        if explicit in ("jira", "trello"):
            return explicit
        t = (text or "").lower()
        if re.search(r"\b(local|database|db)\b", t):
            return "database"
        if re.search(r"\bjira\b", t):
            return "jira"
        if re.search(r"\btrello\b", t):
            return "trello"
        return ""

    def _extract_board_name_for_open(self, text: str = "", board_name: str = "") -> str:
        if board_name and board_name.strip():
            return board_name.strip()
        t = (text or "").strip()
        patterns = (
            r"\bopen\s+(?:the\s+)?(?:(?:local|jira|trello)\s+)?(.+?)\s+(?:ticket\s+)?board\b",
            r"\b(?:show|go\s+to|switch\s+to|launch)\s+(?:the\s+)?(?:(?:local|jira|trello)\s+)?(.+?)\s+(?:ticket\s+)?board\b",
        )
        for pattern in patterns:
            m = re.search(pattern, t, re.IGNORECASE)
            if not m:
                continue
            name = (m.group(1) or "").strip(" .,!?:;")
            if name and name.lower() not in {"ticket", "kanban", "the", "a", "my"}:
                return name
        return ""

    def _find_open_board_candidates(
        self,
        board_name: str = "",
        board_id: Optional[int] = None,
        source_provider: str = "",
        text: str = "",
    ) -> List[Dict]:
        hint = self._infer_board_source_from_text(text, source_provider)
        name = self._extract_board_name_for_open(text, board_name)
        candidates: List[Dict] = []

        def add_local() -> None:
            board = self._find_board(board_id, name or None)
            if board:
                candidates.append(
                    {
                        "source": "database",
                        "id": board["id"],
                        "name": board["name"],
                        "board_url": "",
                    }
                )

        def add_external(provider: str) -> None:
            board, _boards = self._find_external_board(provider, board_id, name, text)
            if board:
                candidates.append(
                    {
                        "source": provider,
                        "id": board["id"],
                        "name": board["name"],
                        "board_url": board.get("url", ""),
                        "project_name": board.get("project_name", ""),
                        "project_key": board.get("project_key", ""),
                    }
                )

        if hint in ("", "database"):
            add_local()
        if hint == "jira":
            add_external("jira")
        elif hint == "trello":
            add_external("trello")
        elif hint == "" and name:
            add_external("jira")
            add_external("trello")

        if not candidates and not name and not board_id:
            active_board, _ = self._get_active_board(auto_recover=True)
            if active_board:
                candidates.append(
                    {
                        "source": "database",
                        "id": active_board["id"],
                        "name": active_board["name"],
                        "board_url": "",
                    }
                )

        seen = set()
        unique: List[Dict] = []
        for candidate in candidates:
            key = (candidate["source"], str(candidate["id"]))
            if key in seen:
                continue
            seen.add(key)
            unique.append(candidate)
        return unique

    def _set_active_local_board(self, board_id: int) -> None:
        from distr.core.db.kanban import KanbanBoard as KB

        with self._get_session() as s:
            s.query(KB).filter(KB.in_use == True).update({"in_use": False})
            board = orm_get_by_id(s, KB, board_id)
            if board:
                board.in_use = True
                s.commit()
                self._last_board_id = board_id

    def _action_open_board(
        self,
        board_id: Optional[int] = None,
        board_name: str = "",
        source_provider: str = "",
        text: str = "",
    ) -> str:
        """Open the Ticket Board UI in the browser, optionally deep-linked to a specific board."""
        candidates = self._find_open_board_candidates(board_name, board_id, source_provider, text)
        source_hint = self._infer_board_source_from_text(text, source_provider)

        if not candidates:
            from distr.core.agent.tools.chat.open_page import OpenPageTool

            return OpenPageTool(chat_manager=self.chat_manager)._open_url("/tickets/", "ticket board")

        if len(candidates) > 1 and not board_id and not source_hint:
            lines = []
            for candidate in candidates:
                label = "local" if candidate["source"] == "database" else candidate["source"]
                path = self._ticket_board_path(
                    candidate["source"],
                    candidate["id"],
                    candidate.get("board_url", ""),
                )
                lines.append(
                    f"- '{candidate['name']}' ({label}, ID {candidate['id']}){self._format_jira_project_suffix(candidate)} → {path}"
                )
            ref = (
                "Multiple boards match that name. Say which source to open (local, Jira, or Trello), "
                "or call open_board with source_provider:\n" + "\n".join(lines)
            )
            spoken = (
                f"I found {len(candidates)} boards with that name. "
                "Tell me whether you want the local, Jira, or Trello one."
            )
            return voice_then_reference(spoken, ref)

        target = candidates[0]
        if target["source"] == "database":
            self._set_active_local_board(int(target["id"]))

        url = self._open_ticket_board_in_browser(
            target["source"],
            target["id"],
            target.get("board_url", ""),
        )
        if not url:
            return voice_then_reference(
                "The web server is not ready, so I could not open the board in your browser.",
                "Error: Web server is not ready. Try again in a moment.",
            )

        src_label = {"database": "local", "jira": "Jira", "trello": "Trello"}.get(
            target["source"], target["source"]
        )
        spoken = f"I opened the {target['name']} board in your browser."
        ref = f"Opened '{target['name']}' ({src_label}) in the Ticket Board UI."
        return voice_then_reference(spoken, ref)

    # ── Activate board ────────────────────────────────────────────────────

    def _action_activate_board(self, board_id=None, board_name=None) -> str:
        """Set a board as the active/in-use board. Future ticket commands default to this board."""
        board = self._find_board(board_id, board_name)
        if not board:
            return voice_then_reference(
                "I could not find a board with that name.",
                f"Board '{board_name or board_id}' not found.",
            )

        self._set_active_local_board(board["id"])
        return voice_then_reference(
            f"{board['name']} is now your active board.",
            f"Board '{board['name']}' is now your active board. This board is a fallback when no project can be inferred.",
        )

    # ── Send ticket to CLI ────────────────────────────────────────────────

    def _action_decide_proposal(self, decision: str, ticket_id=None) -> str:
        """Approve or decline the waiting proposal / checkpoint by voice or text from the remote app."""
        from distr.core.initiative.approval_notice import decide_pending

        out = decide_pending(decision, ticket_id=ticket_id or None, surface="remote")
        return voice_then_reference(out["text"], out["text"])

    def _action_send_to_cli(self, ticket_id, *, approved: bool = False, structured: bool = False):
        try:
            result = self._dispatch_cli_ticket(ticket_id, approved=approved)
        except Exception as exc:
            logger.warning("Ticket CLI dispatch could not start", exc_info=True)
            result = {"status": "failed", "message": "The ticket could not start. It is still waiting."}
        return result if structured else result["message"]

    def _dispatch_cli_ticket(self, ticket_id, *, approved: bool = False) -> dict:
        """Send ONE named ticket to the project's coding backend. Returns at once; the run continues
        in the background on the ticket's Development thread, with its timer running, and reports
        each step through job progress.

        Unless the owner already approved it (``approved=True``, from the proposal card), a ticket whose
        work would change code is held for the Approve / Decline card instead of starting; other
        tickets run read-only."""
        def respond(status, spoken, reference, **evidence):
            return {"status": status, "message": voice_then_reference(spoken, reference), **evidence}

        if not ticket_id:
            return respond("failed",
                "Tell me which ticket number to send.",
                "send_to_cli needs an explicit ticket_id. Nothing was sent.",
            )

        from distr.core.db.kanban import KanbanTicket, KanbanBoard as KB
        from distr.core.db.projects import Project

        with self._get_session() as s:
            t = orm_get_by_id(s, KanbanTicket, ticket_id)
            if not t:
                return respond("failed",
                    "I could not find that ticket.",
                    f"Ticket #{ticket_id} not found.",
                )

            from distr.core.planning.prerequisites import PlanPrerequisiteError, require_plan_prerequisites
            try:
                require_plan_prerequisites(t.id, session=s)
            except PlanPrerequisiteError as exc:
                return respond("failed", 'That Plan task cannot start until its prerequisites are accepted.', str(exc))
            from distr.core.work_intake.service import ticket_execution_precondition_error
            from distr.core.chat_approvals import current_chat_id
            error = ticket_execution_precondition_error(s, t.id, chat_id=current_chat_id())
            if isinstance(error, dict):
                return respond("queued", error["message"], error["message"], waiting_for=error["waiting_for"])
            if error:
                return respond("failed", "That ticket needs its original request confirmed before it can start.", error)
            title = t.title
            description = t.description or ""
            ticket_id_val = t.id
            complexity = normalize_ticket_complexity(getattr(t, "complexity", None))

            # Resolve project
            project_id = t.linked_project_id
            if not project_id and t.lane:
                board = orm_get_by_id(s, KB, t.lane.board_id)
                if board:
                    project_id = board.default_project_id

            if not project_id:
                return respond("failed",
                    "Link a project to that ticket or its board before sending to Pi.",
                    "No project linked to this ticket or its board. Link a project first.",
                )

            project = orm_get_by_id(s, Project, project_id)
            if not project:
                return respond("failed",
                    "The linked project record is missing.",
                    "Linked project not found.",
                )
            if not project.folder_location:
                return respond("failed",
                    f"Set a folder path on project {project.name} first.",
                    f"Project '{project.name}' has no folder location set.",
                )

            folder = project.folder_location
            project_name = project.name
            board = None
            if t.lane:
                board = orm_get_by_id(s, KB, t.lane.board_id)

            from distr.core.orchestrator_routing import resolve_execution_route

            decision = resolve_execution_route(
                project=project,
                ticket=t,
                board=board,
                complexity=complexity,
                emit_event=True,
            )
            route = decision.to_route_dict()

            from distr.core.kanban.ticket_cli_context import build_kanban_ticket_cli_instruction

            instruction = build_kanban_ticket_cli_instruction(
                s,
                ticket_id_val,
                project_name=project_name,
                project_folder=folder or "",
                project_id=project_id,
            )

        if not approved:
            from distr.core.initiative import pi_write_proposals

            if pi_write_proposals.is_write_instruction(f"{title}\n{description}"):
                source_chat_id = None
                try:
                    from distr.core.chat_approvals import current_chat_id

                    source_chat_id = current_chat_id()
                except Exception:
                    pass
                held = pi_write_proposals.request_ticket_approval(
                    ticket_id_val, int(project_id), project_name, title, f"{title}\n\n{description}".strip(),
                    source_chat_id=source_chat_id,
                )
                return respond("queued",
                    held.get("say_this") or (
                        f"Ticket {ticket_id_val} is waiting for your approval. "
                        "Approval delivery is waiting to be confirmed."
                    ),
                    f"{AWAITING_APPROVAL_MARK} {held['message']}",
                )
            instruction = pi_write_proposals.READ_ONLY_PREFIX + instruction

        # Create audit trail
        audit_id = None
        step_id = None
        try:
            from distr.core.db.workflow import AutoWorkflow, AutoWorkflowStep
            with self._get_session() as s:
                audit = AutoWorkflow(
                    name=f"[Project: {project_name}] Ticket #{ticket_id_val}: {title}",
                    status="in_progress",
                    workflow_type="project_cli",
                )
                s.add(audit)
                s.flush()
                step = AutoWorkflowStep(
                    workflow_id=audit.id, position=0,
                    name=f"Ticket #{ticket_id_val}", instruction=instruction[:500],
                    status="running", tool_used=route.get("backend") or "project_cli",
                )
                s.add(step)
                s.commit()
                audit_id = audit.id
                step_id = step.id
        except Exception as e:
            logger.debug("Could not create audit for send_to_cli: %s", e)

        if self.event_queue:
            try:
                self.event_queue.put(("workflow_updated", {}), block=False)
            except Exception:
                pass

        if not (project_id and folder):
            return respond("failed",
                "That ticket has no project folder to run in.",
                f"Ticket #{ticket_id_val}: no project folder. Nothing was sent.",
            )
        from distr.core.kanban.ticket_work_thread import ensure_ticket_work_thread

        thread_id = ensure_ticket_work_thread(ticket_id_val)
        if not thread_id:
            return respond("failed", "The ticket could not start without its Development thread.",
                           f"Ticket #{ticket_id_val}: Development thread preparation failed.")

        import threading

        threading.Thread(
            target=self._run_cli_ticket_job,
            kwargs=dict(
                ticket_id_val=ticket_id_val, project_id=project_id, project_name=project_name,
                instruction=instruction, route=route, audit_id=audit_id, step_id=step_id,
                thread_id=thread_id, title=title,
            ),
            name=f"ticket-cli-{ticket_id_val}",
            daemon=True,
        ).start()
        return respond(
            "queued",
            f"Ticket {ticket_id_val} is queued, waiting on the {route['backend']} execution session and timer.",
            f"Ticket #{ticket_id_val} queued on Development thread #{thread_id}; waiting on worker startup.",
            started=False, timer_running=False, chat_id=thread_id,
        )

    @staticmethod
    def _job_report(job: str, kind: str, text: str, *, title: str | None = None) -> None:
        try:
            from distr.core.initiative.job_progress import report

            report(job, kind, text, title=title)
        except Exception:
            logger.debug("job progress report skipped", exc_info=True)

    def _run_cli_ticket_job(self, *, ticket_id_val: int, project_id: int, project_name: str, instruction: str,
                            route: dict, audit_id: Any, step_id: Any, thread_id: Any, title: str) -> str:
        """The CLI run itself (background thread). Never raises; returns the outcome line."""
        import asyncio
        import time

        from distr.core.db.kanban import KanbanTicket
        from distr.core.db.projects import Project
        from distr.core.kanban.ticket_work_thread import finish_ticket_run_time
        from distr.core.project_cli_backends import run_project_task

        job = f"ticket:{ticket_id_val}"
        cli_started_at = time.monotonic()
        outcome = ""
        try:
            async def _run_task():
                with self._get_session() as s:
                    project = orm_get_by_id(s, Project, project_id)
                    if not project:
                        raise ValueError(f"Project #{project_id} not found")
                    return await run_project_task(
                        project,
                        instruction,
                        chat_id=int(thread_id) if thread_id else None,
                        audit_id=step_id or audit_id,
                        origin="ticket",
                        ticket_id=ticket_id_val,
                        ticket_complexity=route["complexity"],
                        backend_id_override=route["backend"],
                        model_override=route["model"],
                        codex_reasoning_effort_override=route.get("codex_reasoning_effort"),
                        codex_service_tier_override=route.get("codex_service_tier"),
                        adapter_options={
                            "model_provider": route.get("model_provider") or "",
                            "required_capabilities": ["code", "files"],
                            "task_intent": (route.get("task_profile") or {}).get("intent") or "implementation",
                            "skills": list(route.get("skills") or []),
                        },
                    )

            result = asyncio.run(_run_task())
            if result.success:
                try:
                    with self._get_session() as s:
                        from distr.core.kanban.ticket_time_tracking import add_time_spent_seconds
                        from distr.core.kanban.lifecycle import move_ticket_to_delivery_lane

                        tracked_ticket = orm_get_by_id(s, KanbanTicket, ticket_id_val)
                        if tracked_ticket and not thread_id:
                            # With a thread, the thread timer owns the ticket's time.
                            tracked_ticket.time_spent = add_time_spent_seconds(
                                tracked_ticket.time_spent,
                                max(1, int(time.monotonic() - cli_started_at)),
                            )
                        move_ticket_to_delivery_lane(s, ticket_id_val, "QA")
                        s.commit()
                except ValueError:
                    logger.info("Ticket %s changed lanes during direct CLI execution", ticket_id_val)
                try:
                    from distr.core.kanban.whatsapp_work_lifecycle import notify_post_completion
                    notify_post_completion(
                        ticket_id=ticket_id_val,
                        run_id=int(audit_id or 0),
                        status="completed",
                        result_summary=str(result.output or "")[:1200],
                    )
                except Exception:
                    logger.exception("Could not prepare WhatsApp CLI completion draft")
                try:
                    from distr.core.kanban.jira_work_lifecycle import (
                        notify_telegram_jira_review,
                        prepare_completed_jira_review,
                    )
                    jira_review = prepare_completed_jira_review(
                        ticket_id=ticket_id_val,
                        run_id=int(audit_id or 0),
                        status="completed",
                        result_summary=str(result.output or "")[:1200],
                    )
                    if jira_review:
                        notify_telegram_jira_review(jira_review)
                except Exception:
                    logger.exception("Could not prepare Jira CLI completion review")
                outcome = "completed"
                self._job_report(job, "done", f"ticket #{ticket_id_val} finished; ready for review in QA", title=title)
                return outcome
            try:
                from distr.core.kanban.whatsapp_work_lifecycle import prepare_completed_reply
                prepare_completed_reply(
                    ticket_id=ticket_id_val,
                    run_id=int(audit_id or 0),
                    status="failed",
                    result_summary=str(result.error or result.output or "")[:1200],
                )
            except Exception:
                logger.debug("Could not record WhatsApp CLI failure", exc_info=True)
            self._mark_jira_execution_failed(
                ticket_id_val, str(result.error or result.output or "CLI run failed"), audit_id
            )
            outcome = "failed"
            self._job_report(job, "failed", f"ticket #{ticket_id_val}: {str(result.error or result.output or 'run failed')[:120]}",
                             title=title)
            return outcome
        except Exception as exc:
            logger.warning("Ticket %s CLI run failed", ticket_id_val, exc_info=True)
            self._mark_jira_execution_failed(ticket_id_val, f"CLI dispatch failed: {exc}", audit_id)
            outcome = "failed"
            self._job_report(job, "failed", f"ticket #{ticket_id_val}: the run failed before it finished", title=title)
            return outcome
        finally:
            if thread_id:
                finish_ticket_run_time(thread_id)
            logger.info("Ticket %s CLI run ended: %s (thread %s)", ticket_id_val, outcome or "error", thread_id)

    @staticmethod
    def _mark_jira_execution_failed(ticket_id: Any, error: str, run_id: Any = None) -> None:
        """Leave no Jira lifecycle stuck on 'executing' after a failed CLI run."""
        try:
            from distr.core.kanban.jira_work_lifecycle import mark_execution_failed

            mark_execution_failed(
                ticket_id=int(ticket_id),
                error=error[:500],
                run_id=int(run_id) if run_id else None,
            )
        except Exception:
            logger.debug("Could not mark Jira lifecycle failed", exc_info=True)

    def _action_workflow_overview(self) -> str:
        """Return a concise status report of active workflow runs."""
        from distr.core.workflow.service import get_active_runs

        runs = get_active_runs(limit=25)
        if not runs:
            return voice_then_reference(
                "Nothing is actively running in workflows right now.",
                "No active workflow runs.",
            )
        run_lines = []
        for r in runs[:10]:
            run_lines.append(
                f"- run #{r.get('id')} board='{r.get('board_name') or r.get('board_id')}' "
                f"ticket='{r.get('ticket_title') or r.get('ticket_id')}' step='{r.get('current_step_name') or r.get('current_step_id')}' "
                f"phase={r.get('phase') or 'unknown'} elapsed={r.get('elapsed_seconds', 0)}s"
            )

        ref = "\n".join(["Active workflow runs:", *run_lines])
        spoken = "Here are the active workflow runs."
        return voice_then_reference(spoken, ref)

    def _get_whatsapp_manager(self):
        try:
            from PyQt6.QtWidgets import QApplication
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
            rows = query.order_by(WhatsAppMessage.whatsapp_timestamp.asc()).limit(limit).all()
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

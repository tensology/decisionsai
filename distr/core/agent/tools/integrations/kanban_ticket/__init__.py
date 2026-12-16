"""
Ticket Board Tool - create, list, and manage tickets on Ticket Boards.

Facade package preserving the public KanbanTicketTool, KanbanTicketInput,
TicketDraftInput, and helper API across focused domain mixins.
"""
import html
import json
import logging
import os
import re
import shutil
import unicodedata
import webbrowser
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional

from langchain.tools import BaseTool
from pydantic import BaseModel, Field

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

from .boards import BoardActionsMixin
from .execution import ExecutionDispatchMixin
from .external import ExternalKanbanMixin
from .helpers import (
    AWAITING_APPROVAL_MARK,
    WHATSAPP_WORK_KEYWORDS,
    KanbanTicketInput,
    TicketDraftInput,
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
from .tickets import TicketCrudMixin
from .whatsapp import WhatsAppKanbanMixin

logger = logging.getLogger(__name__)


class KanbanTicketTool(
    WhatsAppKanbanMixin,
    ExecutionDispatchMixin,
    TicketCrudMixin,
    BoardActionsMixin,
    ExternalKanbanMixin,
    BaseTool,
):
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
      move_ticket        — move a ticket to a different lane or board. Always pass ticket_id AND lane_name in the SAME call (example: ticket_id=345, lane_name='QA'). Only set user_confirmed_complete=true when the user explicitly confirms the work is done ('that's done', 'mark it complete') so it moves to Complete and stops its timer.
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

    def _get_session(self):
        from distr.core.db import get_session
        return get_session()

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
        priority: Optional[str] = None,
        complexity: Optional[str] = None,
        ticket_id: int = 0,
        ticket_ids: Optional[List[int]] = None,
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
            # Never hijack explicit create_ticket calls that already supply a title or description.
            has_explicit_ticket_content = bool((title or "").strip() or (description or "").strip())
            if action == "create_ticket" and not has_explicit_ticket_content and "whatsapp" in text_norm and any(
                phrase in text_norm
                for phrase in ("feed", "messages", "message", "came in", "new", "snapshot")
            ):
                if any(phrase in text_norm for phrase in ("create", "ticket", "snapshot")):
                    action = "whatsapp_project_snapshot_to_ticket"
                else:
                    action = "whatsapp_project_feed"

            if action == "create_ticket" and not has_explicit_ticket_content and any(
                phrase in text_norm
                for phrase in ("mp web dev", "store front", "store front", "storefront")
            ) and any(
                phrase in text_norm
                for phrase in ("group", "chat", "message", "photo", "screenshot", "screen shot")
            ):
                action = "whatsapp_project_feed"

            if action == "create_ticket" and not has_explicit_ticket_content and any(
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

            if (
                action in ("create_ticket", "list_boards")
                and not has_explicit_ticket_content
                and re.search(r"\bopen\b", text_norm)
            ):
                if re.search(
                    r"\b(ticket\s+board|kanban(?:\s+board)?|boards?\s+view|jira\s+board|trello\s+board)\b",
                    text_norm,
                ):
                    action = "open_board"
                elif re.search(r"\bopen\s+(?:the\s+)?(?:(?:local|jira|trello)\s+)?\w.+\s+board\b", text_norm):
                    action = "open_board"

            if (
                action == "create_ticket"
                and not has_explicit_ticket_content
                and re.search(r"\b(?:list|show|read|fetch|get|view)\b", text_norm)
                and not re.search(r"\b(?:create|make|add|draft|file|log|snapshot)\b", text_norm)
            ):
                if "jira" in text_norm:
                    action = "list_jira_tickets"
                elif "trello" in text_norm:
                    action = "list_trello_tickets"
                elif re.search(r"\bboards?\b", text_norm) and not re.search(r"\b(?:tickets?|cards?|issues?)\b", text_norm):
                    action = "list_boards"
                elif re.search(r"\b(?:tickets?|cards?|issues?)\b", text_norm):
                    action = "list_tickets"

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
                from distr.core.agent.ticket_intent import is_readonly_ticket_payload

                if is_readonly_ticket_payload(title=title, text=text, description=description):
                    return (
                        "Blocked: read-only ticket listing payload cannot be saved as a new ticket. "
                        "Use action='list_jira_tickets', 'list_trello_tickets', 'list_tickets', or 'list_boards'."
                    )
                return self._action_create_ticket(
                    text=text, board_name=board_name, board_id=board_id or None,
                    lane_name=lane_name, title=title, description=description,
                    priority=priority or "medium",
                    linked_project_id=linked_project_id or None,
                    linked_workflow_id=linked_workflow_id or None,
                    send_to_cli=send_to_cli,
                    complexity=complexity or "auto",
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
                batch_ids = [int(tid) for tid in (ticket_ids or []) if int(tid) > 0]
                if len(batch_ids) > 1 or (batch_ids and not ticket_id):
                    lines = []
                    for tid in batch_ids:
                        res = self._action_update_ticket(
                            tid, title=title,
                            description=description, priority=priority, lane_name=lane_name,
                            linked_project_id=linked_project_id or None,
                            linked_workflow_id=linked_workflow_id or None,
                            send_to_cli=send_to_cli,
                            complexity=complexity,
                        )
                        lines.append(f"- #{tid}: {res.splitlines()[0]}")
                    return f"Updated {len(batch_ids)} ticket(s):\n" + "\n".join(lines)
                return self._action_update_ticket(
                    ticket_id or self._last_ticket_id, title=title,
                    description=description, priority=priority, lane_name=lane_name,
                    linked_project_id=linked_project_id or None,
                    linked_workflow_id=linked_workflow_id or None,
                    send_to_cli=send_to_cli,
                    complexity=complexity,
                )
            elif action == "move_ticket":
                batch_ids = [int(tid) for tid in (ticket_ids or []) if int(tid) > 0]
                if len(batch_ids) > 1 or (batch_ids and not ticket_id):
                    if not lane_name and not (target_board_name or target_board_id or board_name or board_id):
                        return missing_move_ticket_params_error(batch_ids[0], lane_name, text)
                    lines = []
                    for tid in batch_ids:
                        res = self._action_move_ticket(
                            tid,
                            lane_name,
                            target_board_name=target_board_name or kwargs.get("destination_board_name", ""),
                            target_board_id=target_board_id or kwargs.get("destination_board_id", 0) or None,
                            board_name=board_name,
                            board_id=board_id or None,
                            text=text,
                            reason=kwargs.get("move_reason", ""),
                            user_confirmed_complete=bool(kwargs.get("user_confirmed_complete", False)),
                        )
                        lines.append(f"- #{tid}: {res.splitlines()[0]}")
                    return f"Moved {len(batch_ids)} ticket(s):\n" + "\n".join(lines)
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
                    user_confirmed_complete=bool(kwargs.get("user_confirmed_complete", False)),
                )
            elif action == "delete_ticket":
                batch_ids = [int(tid) for tid in (ticket_ids or []) if int(tid) > 0]
                if batch_ids:
                    lines = []
                    for tid in batch_ids:
                        res = self._action_delete_ticket(tid)
                        lines.append(f"- #{tid}: {res.splitlines()[0]}")
                    return f"Processed delete for {len(batch_ids)} ticket(s):\n" + "\n".join(lines)
                if not ticket_id:
                    return voice_then_reference(
                        "Please tell me the ticket ID to delete.",
                        "Error: ticket_id is required for delete_ticket (refusing to guess from previous ticket).",
                    )
                return self._action_delete_ticket(ticket_id)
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
                if not ticket_id:
                    return "Error: ticket_id is required for delete_file."
                return self._action_delete_file(ticket_id, file_path)
            elif action == "add_todo":
                return self._action_add_todo(ticket_id or self._last_ticket_id, todo_text or text)
            elif action == "toggle_todo":
                return self._action_toggle_todo(ticket_id or self._last_ticket_id, todo_text or text)
            elif action == "delete_todo":
                if not ticket_id:
                    return "Error: ticket_id is required for delete_todo."
                return self._action_delete_todo(ticket_id, todo_text or text)
            elif action == "add_link":
                return self._action_add_link(ticket_id or self._last_ticket_id, title, url)
            elif action == "delete_link":
                if not ticket_id:
                    return "Error: ticket_id is required for delete_link."
                return self._action_delete_link(ticket_id, url)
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

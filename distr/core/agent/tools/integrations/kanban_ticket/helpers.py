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
    lane_name: str = Field(default="", description="Lane to move a ticket into (fuzzy matched: QA, In Progress, Backlog, Current, Complete). For move_ticket this is required in the SAME call as ticket_id. Do not send lane_name in a follow-up call on its own.")
    user_confirmed_complete: bool = Field(default=False, description="Set true ONLY when the user explicitly confirmed in conversation that the ticket is done/complete (e.g. 'that's done', 'move it to complete'). Moves the ticket to Complete and stops its timer.")
    move_reason: str = Field(default="", max_length=120, description="Reason for moving a ticket, recorded in lane history.")
    title: str = Field(default="", description="Ticket title")
    description: str = Field(default="", description="Ticket description")
    tickets: List[TicketDraftInput] = Field(default_factory=list, description="For create_ticket_batch: 1-25 complete ticket drafts, created atomically in the supplied order")
    skip_existing_titles: bool = Field(default=True, description="For create_ticket_batch: skip titles already on the board to make retries idempotent")
    priority: Optional[str] = Field(default=None, description="Priority: low, medium, high, critical (defaults to medium on create; omitted on update preserves existing value)")
    complexity: Optional[str] = Field(default=None, description="Ticket complexity: auto, low, medium, high (defaults to auto on create; omitted on update preserves existing value)")
    ticket_id: int = Field(default=0, description="Ticket ID for get/update/move/delete/discuss. For move_ticket, pass ticket_id AND lane_name together in one call (or put 'move #123 to QA' in text).")
    ticket_ids: List[int] = Field(default_factory=list, description="Optional list of Ticket IDs for batch move_ticket, update_ticket, or delete_ticket in one call.")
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

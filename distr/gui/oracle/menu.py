"""Menu and system-tray mixin for OracleWindow.

Handles context-menu creation, tray-icon management, visibility toggling,
EULA gating of menu items, and recording/dictation menu state.
"""

import hashlib
import json
import logging
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import quote

from PySide6 import QtWidgets, QtGui, QtCore
from PySide6.QtGui import QAction, QActionGroup, QKeySequence
from PySide6.QtWidgets import QApplication

from distr.core.hotkeys import (
    DEFAULTS as HOTKEY_DEFAULTS,
    chord_to_qt_sequence,
    format_remote_hotkey_display,
)
from sqlalchemy import desc, nulls_last

from distr.core.db import Action, Chat, Snippet, get_session
from distr.core.chat_title_auto import public_conversation_title
from distr.core.planning.chats import is_plan_chat
from distr.core.db.kanban import KanbanBoard
from distr.core.db.projects import Project
from distr.core.automation.store import list_automations, update_automation
from distr.core.project_startup_terminals import (
    parse_startup_command_lines,
    project_startup_terminals_running,
    start_project_startup_terminals,
    stop_project_startup_terminals,
)
from distr.core.actions.desktop import remember_frontmost_app_if_external
from distr.core.paths import AVATARS_DIR, ICONS_DIR
from distr.core.signals import signal_manager
from distr.core.utils import load_settings_from_db


# ---------------------------------------------------------------------------
# Pure helper – extractable for testing without PySide6
# ---------------------------------------------------------------------------

def get_skin_display_name(skin_name: Optional[str]) -> str:
    """Return the display name for context menu items from a skin name.

    If *skin_name* is a non-empty string it is returned as-is; otherwise
    the fallback ``"Avatar"`` is used.
    """
    if skin_name and isinstance(skin_name, str) and skin_name.strip():
        return skin_name
    return "Avatar"


def format_chat_short_hash(chat_id: Optional[int]) -> str:
    """Return the short hash label shown for a chat ID in the context menu."""
    if not chat_id:
        return "No active agent"
    md5_hash = hashlib.md5(str(chat_id).encode()).hexdigest()
    return f"Agent: #{md5_hash[:6]}"


def format_menu_title(title: str) -> str:
    """Keep the full menu title, with a fallback for blank names."""
    return public_conversation_title(title)


def _truncate_menu_topic(topic: str, *, max_words: int = 5) -> str:
    """Keep a tray-menu topic compact (3-5 words max, truncated cleanly with ellipsis)."""
    cleaned = " ".join((topic or "").split()).strip()
    if not cleaned:
        return ""
    words = cleaned.split(" ")
    if len(words) <= max_words:
        return cleaned
    trimmed = " ".join(words[:max_words]).rstrip(",.;:!?-")
    return f"{trimmed}..."


def format_agent_menu_label(
    agent_name: Optional[str],
    topic: Optional[str],
    *,
    max_words: int = 5,
) -> str:
    """Format an Agents submenu entry as ``Agent Name - Topic`` (max 5-word topic)."""
    name = (agent_name or "").strip()
    cleaned_topic = format_menu_title(topic or "")
    if not name:
        return _truncate_menu_topic(cleaned_topic, max_words=max_words)
    topic_lower = cleaned_topic.lower()
    if (
        not cleaned_topic
        or topic_lower == "new conversation"
        or topic_lower == name.lower()
    ):
        return name
    if topic_lower.startswith(f"{name.lower()} - "):
        cleaned_topic = cleaned_topic[len(name) + 3 :].strip()
    elif topic_lower.startswith(f"{name.lower()}: "):
        cleaned_topic = cleaned_topic[len(name) + 2 :].strip()
    short_topic = _truncate_menu_topic(cleaned_topic, max_words=max_words)
    if not short_topic:
        return name
    return f"{name} - {short_topic}"


def get_agents_for_menu(limit: int = 20) -> list[tuple[int, str]]:
    """Return available agents for the Agents tray submenu as ``(main_chat_id, label)``.

    Each label is formatted as ``Agent Name - Topic`` (or ``Agent Name`` when
    no topic exists yet), ordered to match the Agents sidebar.
    """
    from sqlalchemy import func
    from distr.core.db import ChatAgent, ChatAgentPrefs

    with get_session() as session:
        agent_rows = (
            session.query(ChatAgent, Chat)
            .outerjoin(ChatAgentPrefs, ChatAgentPrefs.agent_id == ChatAgent.id)
            .join(Chat, Chat.id == ChatAgent.main_chat_id)
            .filter(
                Chat.parent_id.is_(None),
                Chat.is_archived.is_(False),
                Chat.is_hidden.is_(False),
            )
            .order_by(
                func.coalesce(ChatAgentPrefs.sort_order, 999999).asc(),
                ChatAgent.id.asc(),
            )
            .limit(max(1, int(limit)))
            .all()
        )
        rows: list[tuple[int, str]] = []
        seen_chat_ids: set[int] = set()
        for agent, chat in agent_rows:
            if int(chat.id) in seen_chat_ids:
                continue
            try:
                params = json.loads(chat.params or "{}")
            except (TypeError, ValueError):
                params = {}
            if is_plan_chat(chat) or isinstance(params.get("development"), dict):
                continue
            seen_chat_ids.add(int(chat.id))
            rows.append((int(chat.id), format_agent_menu_label(agent.name, chat.title)))
        if rows:
            return rows
    return get_recent_chats_for_menu(limit=limit)


def get_recent_chats_for_menu(limit: int = 5) -> list[tuple[int, str]]:
    """Return ordinary Chat conversations, never Development work threads."""
    with get_session() as session:
        chats = (
            session.query(Chat)
            .filter(
                Chat.parent_id.is_(None),
                Chat.is_archived.is_(False),
                Chat.is_hidden.is_(False),
            )
            .order_by(Chat.created_date.desc(), Chat.id.desc())
            .limit(max(20, int(limit) * 8))
            .all()
        )
        rows: list[tuple[int, str]] = []
        for chat in chats:
            try:
                params = json.loads(chat.params or "{}")
            except (TypeError, ValueError):
                params = {}
            if is_plan_chat(chat) or isinstance(params.get("development"), dict):
                continue
            rows.append((chat.id, format_menu_title(chat.title)))
            if len(rows) >= int(limit):
                break
        return rows


def _get_development_threads_for_menu(
    *,
    pinned: bool,
    limit: int,
) -> list[tuple[int, str]]:
    """Return durable Development roots split by their pinned state."""
    with get_session() as session:
        chats = (
            session.query(Chat)
            .filter(
                Chat.parent_id.is_(None),
                Chat.is_archived.is_(False),
                Chat.is_hidden.is_(False),
            )
            .order_by(Chat.modified_date.desc(), Chat.id.desc())
            .yield_per(max(20, int(limit) * 4))
        )
        rows: list[tuple[int, str]] = []
        for chat in chats:
            try:
                params = json.loads(chat.params or "{}")
            except (TypeError, ValueError):
                params = {}
            development = params.get("development")
            if not isinstance(development, dict):
                continue
            if bool(development.get("pinned")) is not pinned:
                continue
            rows.append((int(chat.id), format_menu_title(chat.title or "Development thread")))
            if len(rows) >= int(limit):
                break
        return rows


def get_recent_development_threads_for_menu(limit: int = 5) -> list[tuple[int, str]]:
    """Return recent unpinned Development threads for the tray menu."""
    return _get_development_threads_for_menu(pinned=False, limit=limit)


def get_pinned_development_threads_for_menu(limit: int = 15) -> list[tuple[int, str]]:
    """Return pinned Development threads for the final tray-menu section."""
    return _get_development_threads_for_menu(pinned=True, limit=limit)


def resolve_action_play_name(
    action_id: int,
    title: Optional[str],
    additional_trigger_words: Optional[str],
) -> str:
    """Return the name passed to the action playback service."""
    name = (title or "").strip()
    if name:
        return name
    try:
        words = json.loads(additional_trigger_words or "[]")
        if isinstance(words, list) and words:
            first = str(words[0]).strip()
            if first:
                return first
    except (json.JSONDecodeError, TypeError, ValueError):
        pass
    return f"action_{action_id}"


def action_is_playable(action: Action) -> bool:
    """Return whether an action can be run from the recorded playback service."""
    if action.is_instruction:
        return False
    return bool((action.recording_filename or "").strip())


def get_projects_for_menu() -> list[tuple[int, str, bool, bool]]:
    """Return all projects for the context menu.

    Each row is ``(project_id, label, has_startup_commands, terminals_running)``.
    """
    with get_session() as session:
        projects = session.query(Project).filter(Project.deleted_at.is_(None)).order_by(Project.name.asc()).all()
        rows: list[tuple[int, str, bool, bool]] = []
        for project in projects:
            has_startup = bool(parse_startup_command_lines(project.startup_instructions or ""))
            terminals_running = project_startup_terminals_running(project.id)
            rows.append(
                (
                    project.id,
                    format_menu_title(project.name or "Untitled"),
                    has_startup,
                    terminals_running,
                )
            )
        return rows


def toggle_project_terminals_via_web(project_id: int) -> Optional[dict[str, Any]]:
    """Toggle a project's terminals through the same API used by the web UI."""
    from distr.core.web_runtime import (
        STARTUP_TERMINAL_HTTP_TIMEOUT_SEC,
        internal_api_headers,
        resolve_local_web_base_url,
    )

    base_url = resolve_local_web_base_url()
    if not base_url:
        return None
    status_url = f"{base_url}/api/projects/terminal-status?project_ids={int(project_id)}"
    try:
        status_request = urllib.request.Request(
            status_url,
            headers=internal_api_headers(content_type=""),
            method="GET",
        )
        with urllib.request.urlopen(status_request, timeout=5.0) as response:
            status_payload = json.loads(response.read().decode("utf-8", errors="replace") or "{}")
        status = (status_payload.get("projects") or {}).get(str(int(project_id))) or {}
        action = "stop" if int(status.get("startup_count") or 0) > 0 else "start"
        action_request = urllib.request.Request(
            f"{base_url}/api/projects/{int(project_id)}/startup-terminals/{action}",
            data=b"{}",
            headers=internal_api_headers(),
            method="POST",
        )
        with urllib.request.urlopen(
            action_request,
            timeout=STARTUP_TERMINAL_HTTP_TIMEOUT_SEC,
        ) as response:
            return json.loads(response.read().decode("utf-8", errors="replace") or "{}")
    except Exception as exc:
        logger.warning("Could not toggle project %s terminals through web API: %s", project_id, exc)
        return None


def get_development_boards_for_menu(
    limit: int = 20,
) -> list[tuple[str, str, str, str, Optional[int], bool, bool]]:
    """Return boards with the terminal state of their linked project."""
    with get_session() as session:
        boards = (
            session.query(KanbanBoard)
            .filter(KanbanBoard.archived.is_(False))
            .order_by(KanbanBoard.position.asc(), KanbanBoard.name.asc(), KanbanBoard.id.asc())
            .limit(limit)
            .all()
        )
        rows: list[tuple[str, str, str, str, Optional[int], bool, bool]] = []
        for board in boards:
            source = (board.source or "database").strip().lower()
            if source in {"jira", "trello"}:
                board_key = (board.external_board_id or "").strip()
                if not board_key:
                    continue
            else:
                source = "database"
                board_key = str(int(board.id))
            project_id = int(board.default_project_id) if board.default_project_id else None
            project = session.get(Project, project_id) if project_id else None
            has_startup = bool(
                project and parse_startup_command_lines(project.startup_instructions or "")
            )
            rows.append(
                (
                    source,
                    board_key,
                    format_board_menu_label(board.name or "Untitled board", source),
                    (board.external_url or "").strip(),
                    project_id,
                    has_startup,
                    bool(project_id and project_startup_terminals_running(project_id)),
                )
            )
        return rows



def get_planning_projects_for_menu() -> list[tuple[int, str, str]]:
    """Return projects that actually have explored planning content, in hub order.

    A project is included only when it has a linked non-archived board AND at
    least one planning workspace containing a non-archived plan item with
    content, a project spec, or a page node.
    """
    from sqlalchemy import func
    from distr.core.db.workflow import PlanItem, PlanWorkspace
    from distr.core.db.planning_engine import PlanPageNode, PlanProjectSpec

    with get_session() as session:
        boards = (
            session.query(KanbanBoard)
            .filter((KanbanBoard.archived == False) | (KanbanBoard.archived.is_(None)))
            .order_by(KanbanBoard.position.asc(), KanbanBoard.name.asc(), KanbanBoard.id.asc())
            .all()
        )
        project_ids = {int(board.default_project_id) for board in boards if board.default_project_id}
        if not project_ids:
            return []

        workspaces = (
            session.query(PlanWorkspace.id, PlanWorkspace.project_id)
            .filter(PlanWorkspace.project_id.in_(project_ids))
            .all()
        )
        ws_to_project = {int(ws_id): int(pid) for ws_id, pid in workspaces if pid is not None}
        if not ws_to_project:
            return []

        ws_ids = set(ws_to_project.keys())
        explored_ws_ids: set[int] = set()
        for (ws_id,) in (
            session.query(PlanItem.workspace_id)
            .filter(
                PlanItem.workspace_id.in_(ws_ids),
                (PlanItem.status.is_(None)) | (PlanItem.status != "archived"),
                func.length(func.trim(func.coalesce(PlanItem.content, ""))) > 0,
            )
            .distinct()
            .all()
        ):
            explored_ws_ids.add(int(ws_id))
        for (ws_id,) in (
            session.query(PlanProjectSpec.workspace_id)
            .filter(PlanProjectSpec.workspace_id.in_(ws_ids))
            .distinct()
            .all()
        ):
            explored_ws_ids.add(int(ws_id))
        for (ws_id,) in (
            session.query(PlanPageNode.workspace_id)
            .filter(PlanPageNode.workspace_id.in_(ws_ids))
            .distinct()
            .all()
        ):
            explored_ws_ids.add(int(ws_id))

        explored_project_ids = {
            ws_to_project[ws_id] for ws_id in explored_ws_ids if ws_id in ws_to_project
        }
        if not explored_project_ids:
            return []

        projects = {
            int(project.id): project
            for project in session.query(Project)
            .filter(Project.deleted_at.is_(None), Project.id.in_(explored_project_ids))
            .all()
        }
        rows: list[tuple[int, str, str]] = []
        seen: set[int] = set()
        for board in boards:
            if not board.default_project_id:
                continue
            project_id = int(board.default_project_id)
            project = projects.get(project_id)
            if project is None or project_id in seen:
                continue
            source = (board.source or "database").strip().lower()
            if source in {"jira", "trello"}:
                identity = (board.external_board_id or "").strip()
                if not identity:
                    continue
            else:
                source = "database"
                identity = str(int(board.id))
            seen.add(project_id)
            rows.append(
                (
                    project_id,
                    format_menu_title(project.name or "Untitled"),
                    development_board_key(source, identity),
                )
            )
        return rows


def get_recent_actions_for_menu(limit: int = 10) -> list[tuple[int, str, bool]]:
    """Return recent actions ordered by last run, then modified date."""
    with get_session() as session:
        actions = (
            session.query(Action)
            .order_by(nulls_last(desc(Action.last_run_date)), desc(Action.modified_date))
            .limit(limit)
            .all()
        )
        rows: list[tuple[int, str, bool]] = []
        for action in actions:
            label = format_menu_title(action.title or "Untitled")
            if action.is_instruction:
                label = f"{label} (instruction)"
            rows.append((action.id, label, action_is_playable(action)))
        return rows


logger = logging.getLogger(__name__)

RECENT_CHATS_MENU_LIMIT = 5
AGENTS_MENU_LIMIT = 20
RECENT_ACTIONS_MENU_LIMIT = 10
SNIPPETS_MENU_LIMIT = 20
AUTOMATIONS_MENU_LIMIT = 15
KANBAN_BOARDS_MENU_LIMIT = 20


def is_whatsapp_enabled_in_settings() -> bool:
    """Return True when WhatsApp is connected in app settings."""
    from distr.core.kanban.whatsapp_relay_sync import is_whatsapp_account_connected

    return is_whatsapp_account_connected()


def is_telegram_connected_in_settings(settings: Optional[dict[str, Any]] = None) -> bool:
    """Return True when a Telegram account is linked in app settings."""
    try:
        resolved = settings if isinstance(settings, dict) else (load_settings_from_db() or {})
        accounts = resolved.get("connected_accounts") or []
        return any(
            isinstance(acc, dict)
            and acc.get("provider") == "telegram"
            and bool(acc.get("app_user_id") or acc.get("user_id"))
            for acc in accounts
        )
    except Exception:
        return False


def get_snippets_for_menu(limit: int = SNIPPETS_MENU_LIMIT) -> list[tuple[int, str, str]]:
    """Return snippets for the tray menu as ``(snippet_id, label, remote_hotkey)``."""
    with get_session() as session:
        snippets = (
            session.query(Snippet)
            .order_by(Snippet.title.asc(), Snippet.id.asc())
            .limit(limit)
            .all()
        )
        return [
            (
                int(snippet.id),
                format_menu_title(snippet.title or "Untitled snippet"),
                str(snippet.remote_hotkey or "").strip(),
            )
            for snippet in snippets
        ]


def _apply_menu_shortcut(
    action: QAction,
    modifier: str,
    key: str = "",
    *,
    enabled: bool = True,
) -> None:
    """Show a configured shortcut on the right side of a context-menu action."""
    if not enabled:
        action.setShortcut(QKeySequence())
        action.setShortcutVisibleInContextMenu(False)
        return
    seq = chord_to_qt_sequence(modifier, key)
    if seq:
        action.setShortcut(QKeySequence(seq))
        action.setShortcutVisibleInContextMenu(True)
    else:
        action.setShortcut(QKeySequence())
        action.setShortcutVisibleInContextMenu(False)


def _apply_menu_ptt_shortcut(action: QAction, combo_str: str, *, enabled: bool = True) -> None:
    """Show a modifier-only hold shortcut (push-to-talk / dictation)."""
    modifier = "_".join(
        mod for mod in ("control", "option", "shift", "command")
        if mod in str(combo_str or "").split("_")
    )
    _apply_menu_shortcut(action, modifier, "", enabled=enabled and bool(modifier))


def get_automations_for_menu(limit: int = AUTOMATIONS_MENU_LIMIT) -> list[tuple[str, str, bool]]:
    """Return automations as ``(automation_id, label, enabled)`` from the web store."""
    return [
        (
            automation["id"],
            format_menu_title(automation.get("name") or "Untitled Automation"),
            (automation.get("status") or "active").strip().lower() == "active",
        )
        for automation in list_automations()[:limit]
    ]


def format_skin_folder_label(folder_name: str) -> str:
    """Human-readable label for a skin folder in the tray menu."""
    folder = (folder_name or "").strip()
    if not folder or folder.lower() == "oracle":
        return "Oracle"
    return folder.replace("_", " ").replace("-", " ").strip().title() or folder


def get_available_skins_for_menu(avatars_dir: Optional[str] = None) -> list[tuple[str, str]]:
    """Return installed skins as ``(folder_name, label)`` with Oracle first and visualizers second."""
    from distr.core.skin_discovery import discover_skins

    skins = discover_skins(avatars_dir or AVATARS_DIR)
    skins.sort(key=lambda item: (
        0 if item[0] == "oracle" else (1 if item[1].type == "visualizer" else (2 if item[1].type == "3d" else 3)),
        item[1].name.lower(),
        item[0],
    ))
    return [(folder, config.name) for folder, config in skins]


def format_board_menu_label(name: str, source: Optional[str] = None) -> str:
    """Return a tray-menu board title without embedding the provider in the label."""
    _ = source
    return format_menu_title(name or "Untitled board")


def development_board_key(source: str, board_key: str) -> str:
    """Return the board identity understood by the Development workspace."""
    provider = (source or "database").strip().lower()
    provider = "decisions" if provider == "database" else provider
    return f"{provider}:{str(board_key or '').strip()}"


def organize_board_menu_sections(
    boards: list[tuple[str, str, str, str]],
) -> list[tuple[Optional[str], list[tuple[str, str, str, str]]]]:
    """Group ticket boards for the tray menu: local first, then Jira, then Trello."""
    local_boards = [row for row in boards if row[0] == "database"]
    jira_boards = sorted(
        [row for row in boards if row[0] == "jira"],
        key=lambda row: row[2].lower(),
    )
    trello_boards = sorted(
        [row for row in boards if row[0] == "trello"],
        key=lambda row: row[2].lower(),
    )
    sections: list[tuple[Optional[str], list[tuple[str, str, str, str]]]] = []
    if local_boards:
        sections.append((None, sorted(local_boards, key=lambda row: row[2].lower())))
    if jira_boards:
        sections.append(("Jira", jira_boards))
    if trello_boards:
        sections.append(("Trello", trello_boards))
    return sections




class MenuTrayMixin:
    """Context-menu and system-tray handling for OracleWindow."""

    def create_menu(self):
        # Create a single menu instance that will be shared
        self.menu = QtWidgets.QMenu()

        self.listen_action = QAction("Listening", self.menu)
        self.listen_action.setCheckable(True)
        self.listen_action.setChecked(True)
        self.listen_action.triggered.connect(self.toggle_listening)
        self.menu.addAction(self.listen_action)

        # Add hands-free action after listening action
        hands_free_label = f"Hands-Free Mode: {'ON' if self.is_hands_free else 'OFF'}"
        self.hands_free_action = QAction(hands_free_label, self.menu)
        self.hands_free_action.setCheckable(True)
        self.hands_free_action.setChecked(self.is_hands_free)
        self.hands_free_action.triggered.connect(self.toggle_hands_free)
        self.menu.addAction(self.hands_free_action)

        self.menu.addSeparator()

        self.live_desktop_action = QAction("Basejump Live", self.menu)
        self.live_desktop_action.setToolTip(
            "Tick to start Basejump Live with the model set in Settings > LLMs > Computer Use / Live. Untick to stop."
        )
        self.live_desktop_action.setCheckable(True)
        self.live_desktop_action.setChecked(False)
        self.live_desktop_action.triggered.connect(self.toggle_live_desktop)
        self.menu.addAction(self.live_desktop_action)

        self.pin_active_window_action = QAction("Pin Basejump to Active Window", self.menu)
        self.pin_active_window_action.setToolTip(
            "Isolate Basejump Live input and capture to the currently active native window (Window-Only mode)."
        )
        self.pin_active_window_action.setCheckable(True)
        self.pin_active_window_action.setChecked(False)
        self.pin_active_window_action.triggered.connect(self.toggle_pin_active_window)
        self.menu.aboutToShow.connect(self._sync_live_desktop_action)

        self.menu.addSeparator()

        # Stop dictating action (initially hidden, only visible when dictating)
        self.stop_dictating_action = QAction("Stop Dictating", self.menu)
        self.stop_dictating_action.triggered.connect(self.stop_dictating)
        self.stop_dictating_action.setVisible(False)
        self.menu.addAction(self.stop_dictating_action)

        self.menu.addSeparator()

        self.chat_submenu = QtWidgets.QMenu("Agents", self.menu)
        self.chat_menu_action = self.menu.addMenu(self.chat_submenu)

        self.chats_action = QAction("Manage Agents", self.chat_submenu)
        self.chats_action.triggered.connect(lambda: self._open_web_url("/agents/"))
        self.chat_submenu.addAction(self.chats_action)

        self.chat_submenu.addSeparator()

        self.new_chat_action = QAction("Create New Agent", self.chat_submenu)
        self.new_chat_action.triggered.connect(
            lambda: self._open_web_url("/agents/?create_agent=1")
        )
        self.chat_submenu.addAction(self.new_chat_action)

        self.chat_id_menu_item = None

        self._recent_chats_separator = self.chat_submenu.addSeparator()
        self._recent_chat_actions: list[QAction] = []
        self._recent_chats_action_group = QActionGroup(self.chat_submenu)
        self._recent_chats_action_group.setExclusive(True)

        self.chat_submenu.aboutToShow.connect(self._rebuild_recent_chat_menu_items)

        self.development_submenu = QtWidgets.QMenu("Development", self.menu)
        self.development_menu_action = self.menu.addMenu(self.development_submenu)
        # Compatibility alias used by the EULA visibility map.
        self.step_runner_action = self.development_menu_action
        self.open_development_action = QAction("Manage Development", self.development_submenu)
        self.open_development_action.triggered.connect(lambda: self._open_web_url("/development/"))
        self.development_submenu.addAction(self.open_development_action)
        self.development_submenu.addSeparator()

        # Order matches the left-hand sidebar in the Development web UI:
        # New Thread, Incoming, Automations, Terminals, Reports, Planning, Pinned Threads, Boards.
        self.new_development_action = QAction("New Thread", self.development_submenu)
        self.new_development_action.triggered.connect(lambda: self._open_web_url("/development/new/"))
        self.development_submenu.addAction(self.new_development_action)
        self.development_submenu.addSeparator()

        self.incoming_submenu = QtWidgets.QMenu("Incoming", self.development_submenu)
        self.incoming_menu_action = self.development_submenu.addMenu(self.incoming_submenu)
        self.manage_incoming_action = QAction("Manage Incoming", self.incoming_submenu)
        self.manage_incoming_action.triggered.connect(
            lambda: self._open_web_url("/development/incoming/")
        )
        self.incoming_submenu.addAction(self.manage_incoming_action)
        self.sync_incoming_whatsapp_action = QAction("Sync WhatsApp", self.incoming_submenu)
        self.sync_incoming_whatsapp_action.triggered.connect(
            self._sync_whatsapp_messages_from_menu
        )
        self.incoming_submenu.addAction(self.sync_incoming_whatsapp_action)
        self.incoming_submenu.aboutToShow.connect(self._rebuild_kanban_menu_items)

        self.automations_submenu = QtWidgets.QMenu("Automations", self.development_submenu)
        self.automations_menu_action = self.development_submenu.addMenu(
            self.automations_submenu
        )
        self.manage_automations_action = QAction("Manage Automations", self.automations_submenu)
        self.manage_automations_action.triggered.connect(
            lambda: self._open_web_url("/development/automations/")
        )
        self.automations_submenu.addAction(self.manage_automations_action)
        self._automations_list_separator = self.automations_submenu.addSeparator()
        self._automation_menu_actions: list[QAction] = []
        self.automations_submenu.aboutToShow.connect(self._rebuild_automation_menu_items)

        self.terminals_submenu = QtWidgets.QMenu("Terminals", self.development_submenu)
        self.terminals_menu_action = self.development_submenu.addMenu(self.terminals_submenu)
        self.manage_terminals_action = QAction("Manage Terminals", self.terminals_submenu)
        self.manage_terminals_action.triggered.connect(
            lambda: self._open_web_url("/development/terminals/")
        )
        self.terminals_submenu.addAction(self.manage_terminals_action)
        self._terminals_list_separator = self.terminals_submenu.addSeparator()
        self._terminal_menu_actions: list[QAction] = []
        self.terminals_submenu.aboutToShow.connect(self._rebuild_terminal_menu_items)

        self.reports_action = QAction("Reports", self.development_submenu)
        self.reports_action.triggered.connect(
            lambda: self._open_web_url("/development/reports/")
        )
        self.development_submenu.addAction(self.reports_action)

        self.planning_submenu = QtWidgets.QMenu("Planning", self.development_submenu)
        self._planning_menu_actions: list[QAction] = []
        self.planning_submenu.aboutToShow.connect(self._rebuild_planning_menu_items)
        self.planning_menu_action = self.development_submenu.addMenu(self.planning_submenu)

        self.development_submenu.addSeparator()
        self.pinned_development_submenu = QtWidgets.QMenu(
            "Pinned Threads", self.development_submenu
        )
        self.pinned_development_menu_action = self.development_submenu.addMenu(
            self.pinned_development_submenu
        )
        self.pinned_development_menu_action.setVisible(False)
        self._pinned_development_thread_actions: list[QAction] = []
        self.pinned_development_submenu.aboutToShow.connect(
            self._rebuild_pinned_development_menu_items
        )

        self.projects_submenu = QtWidgets.QMenu("Boards", self.development_submenu)
        self.projects_menu_action = self.development_submenu.addMenu(self.projects_submenu)
        self.manage_projects_action = QAction("Manage Boards", self.projects_submenu)
        self.manage_projects_action.triggered.connect(
            lambda: self._open_web_url("/development/")
        )
        self.projects_submenu.addAction(self.manage_projects_action)
        self._projects_list_separator = self.projects_submenu.addSeparator()
        self._project_menu_actions: list[QAction] = []
        self.projects_submenu.aboutToShow.connect(self._rebuild_project_menu_items)

        # Compatibility aliases retained for settings and older EULA wiring.
        self.kanban_submenu = self.incoming_submenu
        self.kanban_menu_action = self.incoming_menu_action
        self.manage_kanban_action = self.incoming_menu_action
        self.kanban_manage_messages_action = self.manage_incoming_action
        self.kanban_sync_messages_action = self.sync_incoming_whatsapp_action
        self._kanban_board_menu_actions: list[QAction] = []

        self._recent_development_separator = self.development_submenu.addSeparator()
        self._recent_development_separator.setVisible(False)
        self._development_thread_actions: list[QAction] = []

        self.actions_submenu = QtWidgets.QMenu("Actions", self.menu)
        self.actions_menu_action = self.menu.addMenu(self.actions_submenu)

        self.record_action_action = QAction("Start Recording", self.actions_submenu)
        self.record_action_action.triggered.connect(self.start_recording_action)
        self.actions_submenu.addAction(self.record_action_action)

        self.stop_recording_action = QAction("Stop Recording", self.actions_submenu)
        self.stop_recording_action.triggered.connect(self.stop_recording_action_handler)
        self.stop_recording_action.setVisible(False)
        self.actions_submenu.addAction(self.stop_recording_action)

        self.actions_submenu.addSeparator()

        self.manage_actions_action = QAction("Manage Actions", self.actions_submenu)
        self.manage_actions_action.triggered.connect(lambda: self._open_web_url("/actions/"))
        self.actions_submenu.addAction(self.manage_actions_action)

        self._recent_actions_separator = self.actions_submenu.addSeparator()
        self._recent_action_actions: list[QAction] = []
        self.actions_submenu.aboutToShow.connect(self._rebuild_recent_action_menu_items)

        self.snippets_submenu = None
        self.manage_snippets_action = QAction("Manage Snippets", self.menu)
        self.manage_snippets_action.triggered.connect(lambda: self._open_web_url("/snippets/"))
        self.menu.addAction(self.manage_snippets_action)
        self.snippets_menu_action = self.manage_snippets_action
        self._snippet_menu_actions: list[QAction] = []

        self.menu.addSeparator()

        self.monk_mode_action = QAction("Monk Mode", self.menu)
        self.monk_mode_action.setCheckable(True)
        self.monk_mode_action.triggered.connect(self._toggle_monk_mode_from_menu)
        self.menu.addAction(self.monk_mode_action)

        self.telegram_status_action = QAction("Link Telegram...", self.menu)
        self.telegram_status_action.triggered.connect(self._open_telegram_settings_from_menu)
        self.menu.addAction(self.telegram_status_action)
        self.development_submenu.aboutToShow.connect(
            self._refresh_development_menu_visibility
        )
        self.development_submenu.aboutToShow.connect(
            self._rebuild_development_menu_items
        )

        self.menu.addSeparator()

        self.skin_submenu = QtWidgets.QMenu("Skin", self.menu)
        self.skin_menu_action = self.menu.addMenu(self.skin_submenu)
        self.manage_skins_action = QAction("Manage Skins", self.skin_submenu)
        self.manage_skins_action.triggered.connect(lambda: self._open_web_url("/settings#skins"))
        self.skin_submenu.addAction(self.manage_skins_action)
        self.skin_submenu.addSeparator()
        self.toggle_visibility_skin_action = QAction("Hide Avatar", self.skin_submenu)
        self.toggle_visibility_skin_action.triggered.connect(self.toggle_visibility)
        self.skin_submenu.addAction(self.toggle_visibility_skin_action)
        self.skin_submenu.addSeparator()
        self.skin_prev_action = QAction("Previous Skin", self.skin_submenu)
        self.skin_prev_action.triggered.connect(self._skin_previous_from_menu)
        self.skin_submenu.addAction(self.skin_prev_action)
        self.skin_next_action = QAction("Next Skin", self.skin_submenu)
        self.skin_next_action.triggered.connect(self._skin_next_from_menu)
        self.skin_submenu.addAction(self.skin_next_action)
        self.oracle_prev_bg_action = QAction("Previous Oracle Background", self.skin_submenu)
        self.oracle_prev_bg_action.triggered.connect(self._oracle_background_previous_from_menu)
        self.skin_submenu.addAction(self.oracle_prev_bg_action)
        self.oracle_next_bg_action = QAction("Next Oracle Background", self.skin_submenu)
        self.oracle_next_bg_action.triggered.connect(self._oracle_background_next_from_menu)
        self.skin_submenu.addAction(self.oracle_next_bg_action)
        self.skin_decrease_size_action = QAction("Decrease Size", self.skin_submenu)
        self.skin_decrease_size_action.triggered.connect(self._skin_decrease_size_from_menu)
        self.skin_submenu.addAction(self.skin_decrease_size_action)
        self.skin_increase_size_action = QAction("Increase Size", self.skin_submenu)
        self.skin_increase_size_action.triggered.connect(self._skin_increase_size_from_menu)
        self.skin_submenu.addAction(self.skin_increase_size_action)

        # --- Voice player: visibility switch plus its own size controls. ---
        self.skin_submenu.addSeparator()
        self.voice_player_action = QAction("Voice Player", self.skin_submenu)
        self.voice_player_action.setCheckable(True)
        self.voice_player_action.triggered.connect(self._toggle_voice_player_from_menu)
        self.skin_submenu.addAction(self.voice_player_action)
        self.voice_player_increase_action = QAction("Increase Size", self.skin_submenu)
        self.voice_player_increase_action.triggered.connect(self._voice_player_increase_size_from_menu)
        self.skin_submenu.addAction(self.voice_player_increase_action)
        self.voice_player_decrease_action = QAction("Decrease Size", self.skin_submenu)
        self.voice_player_decrease_action.triggered.connect(self._voice_player_decrease_size_from_menu)
        self.skin_submenu.addAction(self.voice_player_decrease_action)
        self._skin_list_separator = self.skin_submenu.addSeparator()
        self._skin_menu_actions: list[QAction] = []
        self._last_skin_menu_signature: list[tuple[str, str]] | None = None
        self._skins_action_group = QActionGroup(self.skin_submenu)
        self._skins_action_group.setExclusive(True)
        self.skin_submenu.aboutToShow.connect(self._update_skin_submenu_items)
        self.skin_submenu.aboutToShow.connect(self._refresh_voice_player_menu_state)
        self._rebuild_skin_list_menu_items()

        self.preferences_submenu = QtWidgets.QMenu("Preferences", self.menu)
        self.preferences_menu_action = self.menu.addMenu(self.preferences_submenu)
        self.manage_preferences_action = QAction("Manage Preferences", self.preferences_submenu)
        self.manage_preferences_action.triggered.connect(
            lambda: self._open_web_url("/settings#general")
        )
        self.preferences_submenu.addAction(self.manage_preferences_action)
        self.preferences_submenu.addSeparator()
        self.voice_processing_action = QAction("Echo Cancellation (AEC)", self.preferences_submenu)
        self.voice_processing_action.setToolTip(
            "On by default in hands-free mode and off in push-to-talk. "
            "Changing listening mode restores its default."
        )
        self.voice_processing_action.setCheckable(True)
        self.voice_processing_action.triggered.connect(self._toggle_voice_processing_from_menu)
        self.preferences_submenu.addAction(self.voice_processing_action)
        self.preferences_submenu.aboutToShow.connect(self._refresh_voice_processing_menu_state)
        self.menu.aboutToShow.connect(self._refresh_voice_processing_menu_state)
        self.preferences_submenu.addSeparator()
        self.manage_monk_mode_action = QAction("Manage Monk Mode", self.preferences_submenu)
        self.manage_monk_mode_action.triggered.connect(
            lambda: self._open_web_url("/settings#monk")
        )
        self.preferences_submenu.addAction(self.manage_monk_mode_action)
        self.preferences_submenu.addSeparator()
        preference_section_groups = [
            [
                ("General && Audio", "/settings#general"),
                ("Third Party Vendors", "/settings#thirdparty"),
                ("LLMs", "/settings#llms"),
                ("Initiative", "/settings#initiative"),
            ],
            [
                ("Shortcuts", "/settings#shortcuts"),
                ("Skins", "/settings#skins"),
            ],
            [
                ("Advanced", "/settings#advanced"),
                ("Activity Logs", "/settings#logs"),
            ],
            [
                ("Downloads", "/settings#downloads"),
                ("Mermaid History", "/settings#mermaid"),
            ],
        ]
        self._preferences_section_actions: list[QAction] = []
        try:
            from distr.core.i18n import get_catalog
            from distr.gui.i18n_qt import apply_qt_layout_direction, qt_t

            _qt_phrases = get_catalog().get("phrases") or {}
            apply_qt_layout_direction(self.menu)
            apply_qt_layout_direction(self.preferences_submenu)
        except Exception:
            _qt_phrases = {}
            qt_t = lambda k, default=None, **kw: default or k  # noqa: E731

        for group_index, group in enumerate(preference_section_groups):
            if group_index > 0:
                self.preferences_submenu.addSeparator()
            for label, url in group:
                loc_label = _qt_phrases.get(label, label)
                action = QAction(loc_label, self.preferences_submenu)
                action.triggered.connect(lambda checked=False, path=url: self._open_web_url(path))
                self.preferences_submenu.addAction(action)
                self._preferences_section_actions.append(action)

        self.menu.addSeparator()

        self.about_action = QAction(qt_t("ui.show_about", "About DecisionsAI"), self.menu)
        self.about_action.triggered.connect(self._show_about_from_menu)
        self.menu.addAction(self.about_action)

        self.menu.addSeparator()

        self.exit_action = QAction(qt_t("ui.exit_app", "Exit DecisionsAI"), self.menu)
        # QAction.triggered emits (checked: bool); do not pass it to exit_app(confirm=...)
        self.exit_action.triggered.connect(lambda: self.exit_app())
        self.menu.addAction(self.exit_action)

        # Connect the aboutToShow signal to update the menu
        self.menu.aboutToShow.connect(self.update_menu)

        self._snippet_focus_timer = QtCore.QTimer(self)
        self._snippet_focus_timer.setInterval(1500)
        self._snippet_focus_timer.timeout.connect(remember_frontmost_app_if_external)
        self._snippet_focus_timer.start()

        # Keep weekly Monk Mode boundaries active even when Preferences is not open.
        self._monk_schedule_timer = QtCore.QTimer(self)
        self._monk_schedule_timer.setInterval(30_000)
        self._monk_schedule_timer.timeout.connect(self._reconcile_monk_schedule)
        self._monk_schedule_timer.start()
        QtCore.QTimer.singleShot(2_000, self._reconcile_monk_schedule)

        return self.menu

    def _toggle_monk_mode_from_menu(self, checked: bool) -> None:
        """Apply the tray toggle and restore the tick if permission is declined."""
        try:
            from distr.core.monk_mode import get_monk_mode_service

            state = get_monk_mode_service().set_enabled(bool(checked))
            self.monk_mode_action.setChecked(bool(state["enabled"]))
        except Exception as exc:
            logger.warning("Could not toggle Monk Mode from tray: %s", exc)
            self.monk_mode_action.blockSignals(True)
            self.monk_mode_action.setChecked(not bool(checked))
            self.monk_mode_action.blockSignals(False)
            QtWidgets.QMessageBox.warning(self, "Monk Mode", str(exc))

    def _reconcile_monk_schedule(self) -> None:
        """Apply a schedule transition once, avoiding repeated permission prompts."""
        try:
            from distr.core.monk_mode import get_monk_mode_service

            service = get_monk_mode_service()
            state = service.get_state()
            desired = state.get("scheduled_active_now")
            if desired is None or (state.get("schedule_state") == desired and state.get("hosts_applied")):
                return
            attempt = (
                bool(desired),
                tuple(site.get("hostname", "") for site in state.get("sites", [])),
                bool(state.get("hosts_applied")),
            )
            if getattr(self, "_monk_last_schedule_attempt", None) == attempt:
                return
            self._monk_last_schedule_attempt = attempt
            state = service.reconcile_schedule()
            if state.get("hosts_applied"):
                self._monk_last_schedule_attempt = None
            if getattr(self, "monk_mode_action", None):
                self.monk_mode_action.setChecked(bool(state["enabled"]))
        except Exception as exc:
            logger.warning("Scheduled Monk Mode transition failed: %s", exc)

    def _show_about_from_menu(self) -> None:
        """Show About window and play splash sound (same as chat llama click)."""
        try:
            signal_manager.show_about_window.emit()
        except Exception as exc:
            logger.error("Failed to show about window from menu: %s", exc, exc_info=True)

    # ------------------------------------------------------------------
    # Decisions Live menu toggle (ticked = running, unticked = stopped)
    # ------------------------------------------------------------------

    def _set_live_desktop_checked(self, checked: bool) -> None:
        action = getattr(self, "live_desktop_action", None)
        if action is None:
            return
        action.blockSignals(True)
        action.setChecked(bool(checked))
        action.blockSignals(False)

    def _sync_live_desktop_action(self) -> None:
        """Keep the tick in step with the real Live state whenever the menu opens."""
        bridge = getattr(self, "_live_desktop_runtime", None)
        running = bool(getattr(self, "_live_desktop_active", False)) and bridge is not None and bridge.is_running
        if getattr(self, "_live_desktop_active", False) and not running:
            self._live_desktop_active = False
        self._set_live_desktop_checked(running)
        pin_act = getattr(self, "pin_active_window_action", None)
        if pin_act is not None:
            pinned = bool(bridge is not None and getattr(getattr(bridge, "_window_only_guard", None), "pin", None) is not None)
            pin_act.blockSignals(True)
            pin_act.setChecked(pinned)
            pin_act.blockSignals(False)

    def toggle_pin_active_window(self, checked: bool = False) -> None:
        """Toggle BaseJump Window-Only isolation pin on the active native window."""
        bridge = getattr(self, "_live_desktop_runtime", None)
        if bridge is None:
            return
        if not checked:
            bridge.unpin_window()
            return
        try:
            from distr.core.agent.services.live.live_control import get_frontmost_app_info

            info = get_frontmost_app_info() or {}
            pid = int(info.get("pid") or 0)
            wid = str(info.get("window_id") or info.get("id") or "1")
            bounds = info.get("bounds") or {"x": 0, "y": 0, "width": 1280, "height": 800}
            tok = f"pin-{pid}-{wid}"
            bridge.pin_active_window(
                {
                    "pid": pid or 1,
                    "window_id": wid,
                    "token": tok,
                    "frame": bounds,
                    "display_id": str(info.get("display_id") or "primary"),
                },
                expected_token=tok,
            )
        except Exception as exc:
            logger.warning("Basejump Live: could not pin active window: %s", exc)
            bridge.unpin_window()

    def _close_live_desktop_notice(self) -> None:
        box = getattr(self, "_live_desktop_notice_box", None)
        self._live_desktop_notice_box = None
        if box is not None:
            try:
                box.close()
            except Exception:
                pass

    @staticmethod
    def _spoken_live_desktop_notice(message: str, provider: str = "") -> str:
        """Convert a Basejump Live error/status string into short, natural spoken speech (no raw URLs)."""
        from distr.core.provider_alerts import classify_provider_issue

        return classify_provider_issue(
            provider=provider,
            error_text=message,
            role="base_jump_live",
        ).spoken_text

    def _speak_live_desktop_notice(self, message: str) -> bool:
        """Speak a Basejump Live failure/stop notice and open the provider billing URL if credits are depleted."""
        from distr.core.provider_alerts import notify_provider_issue

        sel = getattr(self, "_live_desktop_selection", None)
        provider = str(getattr(sel, "provider", "") or "")
        queue = self._live_agent_command_queue()
        queued = {"ok": False}

        def _speak(spoken_text: str) -> None:
            if queue is None:
                return
            queue.put(
                ("speak_text_directly", {"text": spoken_text, "speech_source": "user_requested"}),
                block=False,
            )
            queued["ok"] = True

        notify_provider_issue(
            provider=provider,
            error_text=message,
            role="base_jump_live",
            speak_fn=_speak if queue is not None else None,
        )
        return queued["ok"]

    def _notify_live_desktop(self, message: str) -> None:
        """Visible + spoken notice explaining why Basejump Live did not start or stopped."""
        text = str(message or "").strip()
        if not text:
            return
        logger.warning("Basejump Live: %s", text)
        self._speak_live_desktop_notice(text)
        tray = getattr(self, "tray_icon", None)
        tray_usable = False
        if tray is not None:
            try:
                icon_obj = tray.icon() if callable(getattr(tray, "icon", None)) else None
                icon_null = bool(icon_obj.isNull()) if icon_obj is not None and hasattr(icon_obj, "isNull") else False
                tray_usable = bool(tray.isVisible()) and not icon_null
            except Exception:
                tray_usable = False
        if tray_usable:
            try:
                tray.showMessage(
                    "Basejump Live",
                    text,
                    QtWidgets.QSystemTrayIcon.MessageIcon.Warning,
                    8000,
                )
            except Exception:
                tray_usable = False
        if not tray_usable:
            try:
                from distr.core.tensology_notify import show_desktop_notification

                show_desktop_notification("Basejump Live", text)
            except Exception:
                logger.debug("Could not send macOS desktop notification for Basejump Live", exc_info=True)
            try:
                self._close_live_desktop_notice()
                parent = self if isinstance(self, QtWidgets.QWidget) else None
                box = QtWidgets.QMessageBox(parent)
                box.setWindowTitle("Basejump Live")
                box.setIcon(QtWidgets.QMessageBox.Icon.Information)
                box.setTextFormat(QtCore.Qt.TextFormat.PlainText)
                box.setText(text)
                box.setWindowFlag(QtCore.Qt.WindowType.WindowStaysOnTopHint, True)
                settings_btn = None
                if "Settings > LLMs" in text and callable(getattr(self, "_open_web_url", None)):
                    settings_btn = box.addButton("Open LLM Settings", QtWidgets.QMessageBox.ButtonRole.ActionRole)
                elif "Settings > Providers" in text and callable(getattr(self, "_open_web_url", None)):
                    settings_btn = box.addButton("Open Provider Settings", QtWidgets.QMessageBox.ButtonRole.ActionRole)
                ok_btn = box.addButton("OK", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
                box.setDefaultButton(ok_btn)
                box.setEscapeButton(ok_btn)

                def _on_notice_closed(_res: int, b=box, sbtn=settings_btn) -> None:
                    if getattr(self, "_live_desktop_notice_box", None) is b:
                        self._live_desktop_notice_box = None
                    if sbtn is not None and b.clickedButton() is sbtn:
                        target_url = "/settings/#llms" if "Settings > LLMs" in text else "/settings/#providers"
                        try:
                            self._open_web_url(target_url)
                        except Exception:
                            pass

                box.finished.connect(_on_notice_closed)
                self._live_desktop_notice_box = box
                box.show()
                box.raise_()
            except Exception:
                logger.debug("Could not show Basejump Live notice dialog", exc_info=True)

    @staticmethod
    def _live_tts_enabled() -> bool:
        """Read the saved Live "Enable TTS response" setting (default off)."""
        try:
            return bool((load_settings_from_db() or {}).get("live_tts_enabled", False))
        except Exception:
            return False

    @staticmethod
    def _live_tts_route_agent() -> bool:
        """Read whether Basejump Live should route TTS replies to the Agent's configured TTS provider."""
        try:
            return bool((load_settings_from_db() or {}).get("live_tts_route_agent", False))
        except Exception:
            return False

    # Decisions Live hands the mic/speaker over from the main voice pipeline while it runs.
    _LIVE_SUSPEND_ACK_TIMEOUT_S = 6.0

    @staticmethod
    def _live_agent_command_queue():
        try:
            app = QtWidgets.QApplication.instance()
        except Exception:
            return None
        queue = getattr(app, "agent_command_queue", None) if app is not None else None
        proc = getattr(app, "agent_process", None) if app is not None else None
        if queue is None:
            return None
        if proc is not None:
            try:
                if not proc.is_alive():
                    return None
            except Exception:
                pass
        return queue

    @staticmethod
    def _live_suspend_ack_path(token: str):
        from pathlib import Path

        return Path.home() / ".decisions" / "cache" / f"live_voice_suspend_{token}.ack"

    def _suspend_main_voice_for_live(self) -> None:
        """Pause the main voice pipeline (remembering its state on the agent side) and wait until it released audio."""
        if getattr(self, "_live_main_voice_suspended", False):
            return
        queue = self._live_agent_command_queue()
        if queue is None:
            return
        import time as _time
        import uuid as _uuid

        token = _uuid.uuid4().hex[:16]
        ack = self._live_suspend_ack_path(token)
        try:
            ack.unlink(missing_ok=True)
            queue.put(("suspend_for_live", {"token": token}), block=False)
        except Exception as exc:
            logger.warning("Could not pause main voice pipeline for Decisions Live: %s", exc)
            return
        self._live_main_voice_suspended = True
        deadline = _time.monotonic() + min(0.35, float(getattr(self, "_LIVE_SUSPEND_ACK_TIMEOUT_S", 0.35)))
        app_inst = QtWidgets.QApplication.instance()
        while _time.monotonic() < deadline:
            if ack.exists():
                break
            if app_inst is not None:
                app_inst.processEvents(QtCore.QEventLoop.ProcessEventsFlag.AllEvents, 15)
            _time.sleep(0.015)
        else:
            logger.debug("Main voice pipeline suspend ack still pending after non-blocking wait; continuing")
        try:
            ack.unlink(missing_ok=True)
        except Exception:
            pass

    def _resume_main_voice_after_live(self) -> None:
        """Restore the main voice pipeline to the state it had before Decisions Live."""
        if not getattr(self, "_live_main_voice_suspended", False):
            return
        self._live_main_voice_suspended = False
        queue = self._live_agent_command_queue()
        if queue is None:
            return
        payload: dict[str, Any] = {}
        synced_cid = getattr(self, "_live_synced_chat_id", None)
        if synced_cid:
            payload["chat_id"] = int(synced_cid)
        try:
            queue.put(("resume_after_live", payload), block=False)
        except Exception as exc:
            logger.warning("Could not restore main voice pipeline after Decisions Live: %s", exc)

    def _on_live_chat_turn_synced(self, payload: Any) -> None:
        """Relay a persisted Basejump Live turn to the Web UI and Hayley's agent subprocess."""
        if not isinstance(payload, dict):
            return
        raw_cid = payload.get("chat_id")
        if not raw_cid:
            return
        try:
            chat_id = int(raw_cid)
        except (TypeError, ValueError):
            return
        self._live_synced_chat_id = chat_id
        row_id = payload.get("chat_row_id")
        user_text = str(payload.get("user_text") or "")
        assistant_text = str(payload.get("assistant_text") or "")

        try:
            app = QtWidgets.QApplication.instance()
            for holder in (self, app):
                cm = getattr(holder, "chat_manager", None) if holder is not None else None
                if cm is not None and callable(getattr(cm, "clear_chat_history", None)):
                    cm.clear_chat_history(chat_id)
        except Exception:
            pass

        try:
            if user_text:
                signal_manager.chat_message_added.emit(chat_id, "user", user_text, row_id)
            if assistant_text:
                signal_manager.chat_message_added.emit(chat_id, "assistant", assistant_text, row_id)
            signal_manager.chat_updated.emit(chat_id)
        except Exception:
            logger.debug("Could not emit web chat signals for Basejump Live turn", exc_info=True)

        queue = self._live_agent_command_queue()
        if queue is not None:
            try:
                queue.put(("refresh_compacted_chat", {"chat_id": chat_id}), block=False)
            except Exception:
                logger.debug("Could not queue refresh_compacted_chat after Basejump Live turn", exc_info=True)

    def _ensure_live_desktop_bridge(self):
        from distr.gui.oracle.live_runtime import LiveDesktopRuntimeBridge

        bridge = getattr(self, "_live_desktop_runtime", None)
        if bridge is None:
            # Menu toggle speaks replies out loud only when Settings > LLMs > Computer Use / Live
            # "Enable TTS response" is on (off by default). Replies always show in the caption pill.
            def _agent_tts_speak(spoken_text: str) -> None:
                q = self._live_agent_command_queue()
                if q is not None:
                    q.put(("speak_text_directly", {"text": spoken_text, "speech_source": "user_requested"}), block=False)

            def _agent_tts_interrupt() -> None:
                q = self._live_agent_command_queue()
                if q is not None:
                    q.put(("interrupt_tts", {}), block=False)

            bridge = LiveDesktopRuntimeBridge(
                parent=self if isinstance(self, QtCore.QObject) else None,
                speak_replies=self._live_tts_enabled(),
                tts_route_agent=self._live_tts_route_agent(),
                agent_tts_speaker=_agent_tts_speak,
                agent_tts_interrupter=_agent_tts_interrupt,
                require_foreground_approval=False,
                background_only_pointer=True,
            )
            if hasattr(bridge, "chat_turn_synced"):
                bridge.chat_turn_synced.connect(self._on_live_chat_turn_synced)
            if hasattr(bridge, "native_tts_talking_changed"):
                bridge.native_tts_talking_changed.connect(self._on_live_native_tts_talking)
            if hasattr(bridge, "native_tts_levels"):
                bridge.native_tts_levels.connect(self._on_live_native_tts_levels)
            bridge.event_received.connect(self._on_live_desktop_event)
            bridge.confirmation_requested.connect(self._on_live_desktop_confirmation)
            bridge.confirmation_cleared.connect(self._close_live_desktop_confirmation)
            self._live_desktop_runtime = bridge
        return bridge

    def _build_live_desktop_selection(self):
        """Selection the old panel used by default: saved Computer Use / Live model, all displays, default mic."""
        from distr.core.agent.services.s2s import list_live_s2s_models, resolve_live_s2s_selection
        from distr.gui.oracle.live_panel import (
            LiveMicOption,
            LiveSessionSelection,
            discover_displays,
            load_decisions_audio_settings,
        )

        models = list(list_live_s2s_models(configured_only=True) or [])
        model_opt = resolve_live_s2s_selection(models=models) if models else None
        displays = tuple(discover_displays() or [])
        audio_cfg = load_decisions_audio_settings() or {}
        input_device = str(audio_cfg.get("input_device") or "System Default").strip() or "System Default"
        output_device = str(audio_cfg.get("output_device") or "System Default").strip() or "System Default"
        return LiveSessionSelection(
            provider=model_opt.provider if model_opt is not None else "",
            model=model_opt.model if model_opt is not None else "",
            model_label=model_opt.label if model_opt is not None else "No live provider configured",
            model_implemented=bool(model_opt.implemented) if model_opt is not None else False,
            displays=displays,
            microphone=LiveMicOption(device_id=input_device, name=input_device),
            system_audio=False,
            desktop_control=True,
            output_device=output_device,
        )

    @staticmethod
    def _live_missing_key_message() -> str:
        saved_provider = ""
        try:
            from distr.gui.oracle.live_panel import load_saved_live_selection

            saved = load_saved_live_selection()
            saved_provider = saved[0] if saved else ""
        except Exception:
            saved_provider = ""
        names = {"gemini": "Gemini", "openai": "OpenAI", "openrouter": "OpenRouter"}
        key = saved_provider.split("-")[0].split("_")[0]
        name = names.get(key)
        if name:
            return f"Basejump Live could not start. Add your {name} API key in Settings > Providers."
        return "Basejump Live could not start. Add a Gemini, OpenAI, or OpenRouter API key in Settings > Providers."

    def toggle_live_desktop(self, checked: bool = False) -> None:
        """Menu toggle: checked starts Decisions Live, unchecked stops it. Never opens a window."""
        if checked:
            self.start_live_desktop()
        else:
            self.stop_live_desktop("user_stopped")

    def start_live_desktop(self) -> bool:
        bridge = self._ensure_live_desktop_bridge()
        # Re-read on every start so a settings change applies without restarting Decisions.
        # Basejump Live always wakes on live speech (plus optional PTT) with turn-scoped
        # sockets ($0 idle burn) and shows silent prompt/caption replies when TTS is off.
        try:
            bridge._speak_replies = self._live_tts_enabled()
            bridge._tts_route_agent = self._live_tts_route_agent()
            bridge._ptt_gated = False
            bridge._open_on_speech = True
            if getattr(bridge, "_sync_with_active_chat", False):
                from distr.core.agent.services.live.chat_context_bridge import resolve_active_agent_chat_id

                active_cid = resolve_active_agent_chat_id()
                bridge._chat_id = active_cid
                self._live_synced_chat_id = active_cid
        except Exception:
            pass
        try:
            sel = self._build_live_desktop_selection()
        except Exception as exc:
            logger.warning("Could not build Decisions Live selection: %s", exc, exc_info=True)
            self._live_desktop_active = False
            self._set_live_desktop_checked(False)
            self._notify_live_desktop(f"Basejump Live could not start: {exc}")
            return False
        if not sel.provider or not sel.model:
            self._live_desktop_active = False
            self._set_live_desktop_checked(False)
            self._notify_live_desktop(self._live_missing_key_message())
            return False
        if not sel.model_implemented:
            self._live_desktop_active = False
            self._set_live_desktop_checked(False)
            self._notify_live_desktop(f"Basejump Live could not start: {sel.model_label} is not available yet.")
            return False
        if not sel.has_any_source():
            self._live_desktop_active = False
            self._set_live_desktop_checked(False)
            self._notify_live_desktop("Basejump Live could not start: no display or microphone is available.")
            return False
        self._live_desktop_active = True
        self._live_desktop_started_mono = time.monotonic()
        self._live_desktop_selection = sel
        self._suspend_main_voice_for_live()
        try:
            bridge.start(sel)
        except Exception as exc:
            logger.warning("Decisions Live failed to start: %s", exc, exc_info=True)
            self._live_desktop_active = False
            self._set_live_desktop_checked(False)
            try:
                bridge.stop("start_failed")
            except Exception:
                pass
            self._resume_main_voice_after_live()
            self._notify_live_desktop(f"Basejump Live could not start: {exc}")
            return False
        self._set_live_desktop_checked(True)
        show_status = getattr(bridge, "show_status_caption", None)
        if callable(show_status):
            try:
                mode_tag = "voice + captions" if getattr(bridge, "_speak_replies", False) else "prompt captions"
                show_status(f"Basejump Live on ({mode_tag}) - speak anytime (Esc Esc to stop)")
            except Exception:
                pass
        return True

    def pause_live_desktop_for_hotkey(self, reason: str = "hotkey") -> bool:
        """Quick-pause Basejump Live so the user can dictate or speak to the main agent via PTT."""
        if not bool(getattr(self, "_live_desktop_active", False)):
            return False
        timer = getattr(self, "_live_hotkey_resume_timer", None)
        if timer is not None:
            try:
                timer.stop()
            except Exception:
                pass
        bridge = getattr(self, "_live_desktop_runtime", None)
        if bridge is not None and hasattr(bridge, "pause_for_hotkey"):
            try:
                bridge.pause_for_hotkey(reason)
            except Exception as exc:
                logger.debug("Basejump Live pause_for_hotkey failed: %s", exc)
        if not bool(getattr(self, "_live_desktop_paused_for_hotkey", False)):
            self._live_desktop_paused_for_hotkey = True
            self._resume_main_voice_after_live()
        return True

    def resume_live_desktop_after_hotkey(self, delay_ms: int = 2200) -> None:
        """Schedule Basejump Live resume after dictation / agent PTT finishes draining."""
        if not bool(getattr(self, "_live_desktop_active", False)) or not bool(
            getattr(self, "_live_desktop_paused_for_hotkey", False)
        ):
            return

        def _do_resume() -> None:
            if not bool(getattr(self, "_live_desktop_active", False)):
                self._live_desktop_paused_for_hotkey = False
                return
            if not bool(getattr(self, "_live_desktop_paused_for_hotkey", False)):
                return
            self._live_desktop_paused_for_hotkey = False
            self._suspend_main_voice_for_live()
            bridge = getattr(self, "_live_desktop_runtime", None)
            if bridge is not None and hasattr(bridge, "resume_after_hotkey"):
                try:
                    bridge.resume_after_hotkey()
                except Exception as exc:
                    logger.debug("Basejump Live resume_after_hotkey failed: %s", exc)

        timer = getattr(self, "_live_hotkey_resume_timer", None)
        if timer is None:
            timer = QtCore.QTimer(self if isinstance(self, QtCore.QObject) else None)
            timer.setSingleShot(True)
            self._live_hotkey_resume_timer = timer
        try:
            timer.timeout.disconnect()
        except (TypeError, RuntimeError):
            pass
        timer.timeout.connect(_do_resume)
        timer.start(max(250, int(delay_ms)))

    @staticmethod
    def _format_spoken_usd(amount: float) -> str:
        val = max(0.0, float(amount or 0.0))
        if val <= 0.00001:
            return "zero cents"
        if val < 0.01:
            return "under a cent"
        if val < 1.0:
            cents = max(1, int(round(val * 100.0)))
            return f"{cents} cent" if cents == 1 else f"{cents} cents"
        return f"${val:.2f}"

    @staticmethod
    def _format_spoken_duration(seconds: float) -> str:
        total_s = max(1, int(round(float(seconds or 0.0))))
        mins, secs = divmod(total_s, 60)
        if mins == 0:
            return f"{secs} second" if secs == 1 else f"{secs} seconds"
        m_part = f"{mins} minute" if mins == 1 else f"{mins} minutes"
        if secs == 0:
            return m_part
        s_part = f"{secs} second" if secs == 1 else f"{secs} seconds"
        return f"{m_part} {s_part}"

    def _build_live_stop_summary_speech(self, bridge: Any, elapsed_s: float) -> str:
        """Build a concise, natural spoken cost & duration breakdown for the Oracle TTS."""
        cs = {}
        try:
            cs = dict(getattr(bridge, "cost_summary", None) or {})
        except Exception:
            cs = {}
        if not cs:
            try:
                from distr.core.cost_ledger.pricing import estimate_live_socket_cost_usd

                sm = dict(getattr(bridge, "socket_metrics", None) or {})
                open_s = float(sm.get("socket_open_seconds") or 0.0)
                sock_c = estimate_live_socket_cost_usd(open_s, with_video=True)
                cs = {
                    "socket_open_seconds": open_s,
                    "socket_cost_usd": sock_c,
                    "token_cost_usd": 0.0,
                    "total_cost_usd": sock_c,
                    "tool_round_trips": int(getattr(bridge, "_run_tool_round_trips", 0) or 0),
                }
            except Exception:
                cs = {}

        dur_s = max(float(elapsed_s or 0.0), float(cs.get("socket_open_seconds") or 0.0))
        dur_str = self._format_spoken_duration(dur_s)
        total_usd = float(cs.get("total_cost_usd") or 0.0)
        sock_usd = float(cs.get("socket_cost_usd") or 0.0)
        tok_usd = float(cs.get("token_cost_usd") or 0.0)
        steps = int(cs.get("tool_round_trips") or 0)

        step_clause = f" across {steps} {'action' if steps == 1 else 'actions'}" if steps > 0 else ""
        total_str = self._format_spoken_usd(total_usd)
        if total_usd <= 0.00001:
            return f"Basejump Live stopped. Your session ran for {dur_str}{step_clause} and cost zero cents."
        return (
            f"Basejump Live stopped. Your session ran for {dur_str}{step_clause} and cost {total_str}: "
            f"{self._format_spoken_usd(sock_usd)} for the live socket and {self._format_spoken_usd(tok_usd)} for tokens."
        )

    def _speak_live_stop_summary(self, text: str) -> bool:
        clean = " ".join(str(text or "").split())
        if not clean:
            return False
        queue = self._live_agent_command_queue()
        if queue is None:
            return False
        try:
            queue.put(
                ("speak_text_directly", {"text": clean, "speech_source": "user_requested"}),
                block=False,
            )
            return True
        except Exception:
            return False

    def stop_live_desktop(self, reason: str = "user_stopped") -> None:
        was_active = bool(getattr(self, "_live_desktop_active", False))
        started_mono = float(getattr(self, "_live_desktop_started_mono", 0.0) or 0.0)
        elapsed_s = max(0.0, time.monotonic() - started_mono) if started_mono > 0.0 else 0.0
        self._live_desktop_active = False
        self._live_desktop_started_mono = 0.0
        self._live_desktop_paused_for_hotkey = False
        timer = getattr(self, "_live_hotkey_resume_timer", None)
        if timer is not None:
            try:
                timer.stop()
            except Exception:
                pass
        self._close_live_desktop_confirmation()
        bridge = getattr(self, "_live_desktop_runtime", None)
        if bridge is not None and was_active:
            try:
                bridge.stop(reason)
            except Exception as exc:
                logger.warning("Decisions Live stop failed: %s", exc)
        if was_active or getattr(self, "_live_main_voice_suspended", False):
            self._resume_main_voice_after_live()
        self._set_live_desktop_checked(False)
        if was_active and bridge is not None and reason == "user_stopped":
            summary_text = self._build_live_stop_summary_speech(bridge, elapsed_s)
            self._speak_live_stop_summary(summary_text)

    def _on_live_native_tts_talking(self, active: bool) -> None:
        """Keep Oracle avatar lip-sync active during native BaseJump Live audio output."""
        dispatcher = getattr(self, "_event_dispatcher", None)
        if active:
            if dispatcher is not None:
                dispatcher.fire_hook("talking", trigger="basejump_live:native_audio")
            return
        if dispatcher is not None:
            dispatcher.revert_hook("talking", trigger="basejump_live:native_audio_stop")
        reset_lip = getattr(self, "reset_lip_sync", None)
        if callable(reset_lip):
            reset_lip()

    def _on_live_native_tts_levels(self, levels: list, bands: list, hop_ms: int) -> None:
        """Feed live 20 ms RMS + 3-band levels from BaseJump Live native audio into Oracle lip-sync."""
        lip_sync = getattr(self, "_lip_sync", None)
        if lip_sync is not None and getattr(lip_sync, "enabled", False) and not getattr(lip_sync, "is_active", False):
            self._on_live_native_tts_talking(True)
        push_tts = getattr(self, "push_tts_levels", None)
        if callable(push_tts):
            push_tts(levels, bands=bands or None, hop_ms=int(hop_ms or 20))

    def _on_live_desktop_event(self, event: Any) -> None:
        """Untick the menu item when Live stops by itself (Esc Esc, error, disconnect)."""
        if not getattr(self, "_live_desktop_active", False):
            return
        kind = str(getattr(event, "kind", "") or "")
        data = getattr(event, "data", {}) or {}
        message = ""
        if kind == "emergency_stop":
            message = "Basejump Live stopped: Esc pressed twice."
        elif kind == "stop_command":
            message = ""
        elif kind == "display_lost":
            message = "Basejump Live stopped: " + str(
                data.get("message") or "a shared display disconnected."
            )
        elif kind == "budget_exceeded":
            message = "Basejump Live " + str(
                data.get("reason") or "stopped automatically: per-run budget limit reached."
            )
        elif kind == "error":
            message = "Basejump Live stopped: " + str(data.get("message") or "Live session error.")
        elif kind in ("closed", "disconnected", "reconnect", "reconnecting", "session_ended"):
            message = "Basejump Live stopped: the connection closed."
        else:
            return
        self.stop_live_desktop(kind)
        if message:
            self._notify_live_desktop(message)

    def _on_live_desktop_confirmation(self, request_id: str, tool_name: str, args: dict, reason: str) -> None:
        """Risky-action confirmation that used to live in the panel, as a plain native dialog (Deny default)."""
        from distr.gui.oracle.live_panel import format_confirmation_prompt

        self._close_live_desktop_confirmation()
        parent = self if isinstance(self, QtWidgets.QWidget) else None
        box = QtWidgets.QMessageBox(parent)
        box.setWindowTitle("Basejump Live")
        box.setIcon(QtWidgets.QMessageBox.Icon.Question)
        box.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        box.setAttribute(QtCore.Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        box.setText(format_confirmation_prompt(tool_name, args, reason))
        allow = box.addButton("Allow once", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        deny = box.addButton("Deny", QtWidgets.QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(deny)
        box.setEscapeButton(deny)
        box.setWindowFlag(QtCore.Qt.WindowType.WindowStaysOnTopHint, True)

        def _finished(_result: int, rid: str = str(request_id), b=box, a=allow) -> None:
            if getattr(self, "_live_desktop_confirm_box", None) is b:
                self._live_desktop_confirm_box = None
            bridge = getattr(self, "_live_desktop_runtime", None)
            if bridge is not None:
                bridge.resolve_confirmation(rid, b.clickedButton() is a)

        box.finished.connect(_finished)
        self._live_desktop_confirm_box = box
        box.show()
        box.raise_()

    def _close_live_desktop_confirmation(self) -> None:
        box = getattr(self, "_live_desktop_confirm_box", None)
        self._live_desktop_confirm_box = None
        if box is not None:
            try:
                box.finished.disconnect()
            except Exception:
                pass
            try:
                box.close()
            except Exception:
                pass

    def _close_live_desktop_panel(self) -> None:
        """Stop Decisions Live and drop its runtime bridge (called when the oracle closes)."""
        self._live_desktop_active = False
        self._close_live_desktop_confirmation()
        self._close_live_desktop_notice()
        bridge = getattr(self, "_live_desktop_runtime", None)
        if bridge is not None:
            try:
                bridge.stop("oracle_closed")
            except Exception:
                pass
            self._live_desktop_runtime = None
        self._resume_main_voice_after_live()
        self._set_live_desktop_checked(False)

    def toggle_listening(self, checked=None):
        target = bool(checked) if isinstance(checked, bool) else bool(self.listen_action.isChecked())
        if target:
            self.enable_tray()
        else:
            self.disable_tray()

    def on_eula_accepted(self):
        """Handle EULA acceptance - update menu to enable all features."""
        import time
        logging.info("EULA accepted, updating oracle menu to enable all features")
        # Force reload settings from database to get latest EULA status
        time.sleep(0.1)  # Small delay to ensure database commit completes
        self.settings = load_settings_from_db()
        eula_status = self.settings.get('accepted_eula', False)
        logging.info(f"EULA status after reload: {eula_status}")
        # Force menu update to enable all actions
        self.update_menu()
        # Also update the tray icon menu if it exists
        if hasattr(self, 'tray_icon') and self.tray_icon and self.tray_icon.contextMenu():
            self.tray_icon.contextMenu().update()

    def _get_skin_display_name(self) -> str:
        """Get the display name for context menu items from the active skin."""
        skin_name = None
        if hasattr(self, '_skin_config') and self._skin_config is not None:
            skin_name = self._skin_config.name
        return get_skin_display_name(skin_name)

    def update_menu(self):
        # Don't update menu during exit
        if hasattr(self, 'is_exiting') and self.is_exiting:
            return

        remember_frontmost_app_if_external()

        # Always load fresh settings from DB to ensure we have latest EULA status
        fresh_settings = load_settings_from_db()
        eula_accepted = fresh_settings.get('accepted_eula', False)
        logging.debug(f"update_menu: eula_accepted={eula_accepted} (from fresh DB load)")

        # Update cached settings
        self.settings = fresh_settings
        if getattr(self, "monk_mode_action", None):
            self.monk_mode_action.blockSignals(True)
            self.monk_mode_action.setChecked(bool(fresh_settings.get("monk_mode_enabled", False)))
            self.monk_mode_action.blockSignals(False)
        try:
            self.sync_incoming_whatsapp_action.setVisible(
                is_whatsapp_enabled_in_settings()
            )
        except Exception as exc:
            logger.error("Failed to refresh WhatsApp tray visibility: %s", exc)

        # Update skin submenu labels from active skin name
        self._update_skin_submenu_items()

        # Enable/disable features based on EULA acceptance
        features_requiring_eula = [
            self.actions_menu_action,
            self.record_action_action,
            self.manage_actions_action,
            self.chat_menu_action,
            self.new_chat_action,
            self.chats_action,
            self.snippets_menu_action,
            self.manage_snippets_action,
            self.automations_menu_action,
            self.manage_automations_action,
            self.kanban_menu_action,
            self.manage_kanban_action,
            self.kanban_manage_messages_action,
            self.kanban_sync_messages_action,
            self.step_runner_action,
            self.reports_action,
            self.planning_menu_action,
            self.projects_menu_action,
            self.manage_projects_action,
            self.terminals_menu_action,
            self.manage_terminals_action,
            self.skin_menu_action,
            self.manage_skins_action,
            self.toggle_visibility_skin_action,
            self.skin_prev_action,
            self.skin_next_action,
            self.oracle_prev_bg_action,
            self.oracle_next_bg_action,
            self.skin_decrease_size_action,
            self.skin_increase_size_action,
            self.preferences_menu_action,
            self.manage_preferences_action,
            self.monk_mode_action,
            self.manage_monk_mode_action,
            *self._preferences_section_actions,
            self.hands_free_action,
        ]

        # Keep Listening checkbox and label aligned with live state
        sync_listening = getattr(self, "_sync_listening_menu_state", None)
        if callable(sync_listening):
            sync_listening()

        # Hands-free availability depends on listening state
        self.hands_free_action.setEnabled(eula_accepted and self.is_listening)

        for action in features_requiring_eula:
            if action != self.hands_free_action:  # Handle hands_free_action separately
                action.setEnabled(eula_accepted)

        # If EULA not accepted, add tooltips explaining why
        if not eula_accepted:
            tooltip = "Accept EULA in Preferences to enable this feature"
            for action in features_requiring_eula:
                if action != self.hands_free_action:
                    action.setToolTip(tooltip)
        else:
            # Clear tooltips when EULA is accepted, set hands-free specific tooltip
            for action in features_requiring_eula:
                if action != self.hands_free_action:
                    action.setToolTip("")

            # Set hands-free specific tooltip when listening is disabled
            if not self.is_listening:
                self.hands_free_action.setToolTip("Enable listening first to use hands-free mode")
            else:
                self.hands_free_action.setToolTip("")

        # Keep "Create New Agent" enabled whenever EULA is accepted (it opens the modal).
        if getattr(self, "new_chat_action", None) is not None and eula_accepted:
            self.new_chat_action.setEnabled(True)
            self.new_chat_action.setToolTip("")

        # Update Telegram link status item (checked & read-only when linked; opens Preferences when not)
        self._refresh_telegram_status_action(fresh_settings, eula_accepted)

        # Update recording menu state
        self._update_recording_menu_state()

        # Update dictation menu state
        self._update_dictation_menu_state()

        self._refresh_menu_shortcuts()

        self._update_chat_id_display(
            self.chat_manager.get_current_chat() if getattr(self, "chat_manager", None) else None
        )

    def _refresh_menu_shortcuts(self) -> None:
        """Apply configured shortcut labels to context-menu actions."""
        settings = getattr(self, "settings", None) or load_settings_from_db()

        ptt_enabled = bool(settings.get("global_ptt_hotkey_enabled", True))
        ptt_combo = str(
            settings.get("global_ptt_hotkey_combo", HOTKEY_DEFAULTS["global_ptt_hotkey_combo"])
        )
        _apply_menu_ptt_shortcut(self.listen_action, ptt_combo, enabled=ptt_enabled)

        dict_combo = None
        if hasattr(self, "_get_dictation_hotkey_combo"):
            dict_combo = self._get_dictation_hotkey_combo()
        if dict_combo:
            mod, key = dict_combo
            _apply_menu_shortcut(self.stop_dictating_action, mod, key)
        else:
            _apply_menu_shortcut(self.stop_dictating_action, "", "", enabled=False)

        recording_enabled = bool(settings.get("recording_hotkey_enabled", True))
        if hasattr(self, "_get_recording_hotkey_combo"):
            rec_mod, rec_key = self._get_recording_hotkey_combo()
            _apply_menu_shortcut(
                self.record_action_action,
                rec_mod,
                rec_key,
                enabled=recording_enabled,
            )

        if hasattr(self, "_get_oracle_size_down_hotkey_combo"):
            mod, key = self._get_oracle_size_down_hotkey_combo()
            _apply_menu_shortcut(self.skin_decrease_size_action, mod, key)
        if hasattr(self, "_get_oracle_size_up_hotkey_combo"):
            mod, key = self._get_oracle_size_up_hotkey_combo()
            _apply_menu_shortcut(self.skin_increase_size_action, mod, key)

        if hasattr(self, "_get_hotkey_action_combos"):
            combos = self._get_hotkey_action_combos() or {}
            submenu_shortcuts = {
                self.chat_menu_action: "open_chat",
                self.projects_menu_action: "open_projects",
                self.actions_menu_action: "open_actions",
                self.snippets_menu_action: "open_snippets",
                self.step_runner_action: "open_workflows",
                self.automations_menu_action: "open_automations",
                self.preferences_menu_action: "open_preferences",
            }
            for action, combo_name in submenu_shortcuts.items():
                combo = combos.get(combo_name)
                if combo and combo[0]:
                    _apply_menu_shortcut(action, combo[0], combo[1])
                else:
                    _apply_menu_shortcut(action, "", "", enabled=False)

            prev = combos.get("skin_prev")
            nxt = combos.get("skin_next")
            if prev and prev[0]:
                _apply_menu_shortcut(self.skin_prev_action, prev[0], prev[1])
                _apply_menu_shortcut(self.oracle_prev_bg_action, prev[0], prev[1])
            if nxt and nxt[0]:
                _apply_menu_shortcut(self.skin_next_action, nxt[0], nxt[1])
                _apply_menu_shortcut(self.oracle_next_bg_action, nxt[0], nxt[1])

    def _update_chat_id_display(self, chat_id: Optional[int]) -> None:
        """Update the disabled chat ID row inside the Chat submenu."""
        if not getattr(self, "chat_id_menu_item", None):
            return
        self.chat_id_menu_item.setText(format_chat_short_hash(chat_id))

    def _rebuild_recent_chat_menu_items(self) -> None:
        """Refresh the available agents list with a tick on the active one."""
        if not getattr(self, "chat_submenu", None):
            return

        for action in self._recent_chat_actions:
            self._recent_chats_action_group.removeAction(action)
            self.chat_submenu.removeAction(action)
            action.deleteLater()
        self._recent_chat_actions.clear()

        current_chat_id = None
        if getattr(self, "chat_manager", None):
            current_chat_id = self.chat_manager.get_current_chat()

        self._update_chat_id_display(current_chat_id)

        try:
            recent_chats = get_agents_for_menu(AGENTS_MENU_LIMIT)
        except Exception as e:
            logger.error("Failed to load agents for menu: %s", e)
            recent_chats = []

        self._recent_chats_separator.setVisible(bool(recent_chats))

        eula_accepted = bool((getattr(self, "settings", None) or {}).get("accepted_eula", False))

        for chat_id, title in recent_chats:
            action = QAction(title, self.chat_submenu)
            action.setCheckable(True)
            action.setData(chat_id)
            action.setChecked(chat_id == current_chat_id)
            action.setEnabled(eula_accepted)
            action.setActionGroup(self._recent_chats_action_group)
            action.triggered.connect(
                lambda checked=False, cid=chat_id: self._load_chat_from_menu(cid)
            )
            self.chat_submenu.addAction(action)
            self._recent_chat_actions.append(action)

    def _rebuild_project_menu_items(self) -> None:
        """Build direct Development board links without nested action menus."""
        if not getattr(self, "projects_submenu", None):
            return

        for action in self._project_menu_actions:
            self.projects_submenu.removeAction(action)
            action.deleteLater()
        self._project_menu_actions.clear()

        try:
            boards = get_development_boards_for_menu()
        except Exception as e:
            logger.error("Failed to load Development boards for menu: %s", e)
            boards = []

        eula_accepted = bool((getattr(self, "settings", None) or {}).get("accepted_eula", False))
        if not boards:
            empty = QAction("No boards", self.projects_submenu)
            empty.setEnabled(False)
            self.projects_submenu.addAction(empty)
            self._project_menu_actions.append(empty)
            return

        for source, board_key, title, _external_url, _project_id, _has_startup, _running in boards:
            board_identity = development_board_key(source, board_key)
            board_action = QAction(title, self.projects_submenu)
            board_action.setEnabled(eula_accepted)
            board_action.triggered.connect(
                lambda checked=False, key=board_identity: self._open_development_board_from_menu(
                    key, view="kanban"
                )
            )
            self.projects_submenu.addAction(board_action)
            self._project_menu_actions.append(board_action)


    def _rebuild_planning_menu_items(self) -> None:
        """List the projects the Planning hub can open."""
        if not getattr(self, "planning_submenu", None):
            return

        for action in self._planning_menu_actions:
            self.planning_submenu.removeAction(action)
            action.deleteLater()
        self._planning_menu_actions.clear()

        try:
            projects = get_planning_projects_for_menu()
        except Exception as e:
            logger.error("Failed to load Planning projects for menu: %s", e)
            projects = []

        eula_accepted = bool((getattr(self, "settings", None) or {}).get("accepted_eula", False))
        if not projects:
            empty = QAction("No projects", self.planning_submenu)
            empty.setEnabled(False)
            self.planning_submenu.addAction(empty)
            self._planning_menu_actions.append(empty)
            return

        for _project_id, title, board_key in projects:
            project_action = QAction(title, self.planning_submenu)
            project_action.setEnabled(eula_accepted)
            project_action.triggered.connect(
                lambda checked=False, key=board_key: self._open_development_board_from_menu(
                    key, view="plan"
                )
            )
            self.planning_submenu.addAction(project_action)
            self._planning_menu_actions.append(project_action)

    def _refresh_telegram_status_action(
        self,
        settings: Optional[dict[str, Any]] = None,
        eula_accepted: Optional[bool] = None,
    ) -> None:
        action = getattr(self, "telegram_status_action", None)
        if action is None:
            return
        if eula_accepted is None:
            eula_accepted = bool((getattr(self, "settings", None) or {}).get("accepted_eula", False))
        connected = is_telegram_connected_in_settings(settings)
        action.blockSignals(True)
        if connected:
            action.setText("Telegram Connected")
            action.setCheckable(True)
            action.setChecked(True)
            action.setEnabled(False)
            action.setToolTip("Telegram is linked to this app")
        else:
            action.setText("Link Telegram...")
            action.setCheckable(False)
            action.setChecked(False)
            action.setEnabled(bool(eula_accepted))
            action.setToolTip(
                ""
                if eula_accepted
                else "Accept EULA in Preferences to enable this feature"
            )
        action.blockSignals(False)

    def _open_telegram_settings_from_menu(self) -> None:
        if not self._check_eula_accepted():
            return
        if is_telegram_connected_in_settings():
            return
        self._open_web_url("/settings#thirdparty")

    def _rebuild_terminal_menu_items(self) -> None:
        """Build checkable project terminal toggles for projects with saved terminal commands."""
        if not getattr(self, "terminals_submenu", None):
            return

        for action in self._terminal_menu_actions:
            self.terminals_submenu.removeAction(action)
            action.deleteLater()
        self._terminal_menu_actions.clear()

        try:
            projects = [
                row
                for row in get_projects_for_menu()
                if row[2] or row[3]
            ]
        except Exception as e:
            logger.error("Failed to load project terminals for menu: %s", e)
            projects = []

        eula_accepted = bool((getattr(self, "settings", None) or {}).get("accepted_eula", False))
        if not projects:
            empty = QAction("No terminal projects", self.terminals_submenu)
            empty.setEnabled(False)
            self.terminals_submenu.addAction(empty)
            self._terminal_menu_actions.append(empty)
            return

        for project_id, title, has_startup, running in projects:
            terminal_action = QAction(title, self.terminals_submenu)
            terminal_action.setCheckable(True)
            terminal_action.setChecked(bool(running))
            terminal_action.setEnabled(eula_accepted and (has_startup or running))
            terminal_action.setToolTip(
                "Stop terminals" if running else "Start terminals"
            )
            terminal_action.triggered.connect(
                lambda checked=False, pid=project_id: self._handle_project_from_menu(int(pid))
            )
            self.terminals_submenu.addAction(terminal_action)
            self._terminal_menu_actions.append(terminal_action)

    def _open_development_board_from_menu(
        self,
        board_key: str,
        *,
        view: str = "",
        edit: bool = False,
    ) -> None:
        if not self._check_eula_accepted():
            return
        provider, _, identity = str(board_key).partition(":")
        url = f"/development/boards/{quote(provider, safe='')}/{quote(identity, safe='')}/"
        if view:
            url += f"{quote(view, safe='')}/"
        if edit:
            url += "settings/"
        self._open_web_url(url)

    def _handle_project_from_menu(self, project_id: int) -> None:
        """Toggle the terminal commands for a board's linked project."""
        if not self._check_eula_accepted():
            return

        try:
            web_result = toggle_project_terminals_via_web(project_id)
            if web_result is not None:
                logger.info(
                    "Oracle menu: project %s terminal API action=%s success=%s",
                    project_id,
                    web_result.get("action"),
                    web_result.get("success"),
                )
                return
            if project_startup_terminals_running(project_id):
                result = stop_project_startup_terminals(project_id, announce=True)
                logger.info(
                    "Oracle menu: stopped project %s terminals stopped=%s",
                    project_id,
                    result.stopped,
                )
                return

            with get_session() as session:
                project = session.query(Project).filter(Project.deleted_at.is_(None), Project.id == project_id).first()
                if not project:
                    logger.warning("Oracle menu: project %s not found", project_id)
                    return
                commands = parse_startup_command_lines(project.startup_instructions or "")

            if not commands:
                logger.info("Oracle menu: project %s has no terminal commands", project_id)
                return
            result = start_project_startup_terminals(project_id, announce=True)
            logger.info(
                "Oracle menu: project %s startup result action=%s started=%s failed=%s",
                project_id,
                result.action,
                result.started,
                result.failed,
            )
        except Exception as e:
            logger.error(
                "Oracle menu: failed to handle project %s: %s",
                project_id,
                e,
                exc_info=True,
            )

    def _load_chat_from_menu(self, chat_id: int) -> None:
        """Switch the agent to the selected chat (same path as web Load Chat)."""
        if not self._check_eula_accepted():
            return

        current_chat_id = None
        if getattr(self, "chat_manager", None):
            current_chat_id = self.chat_manager.get_current_chat()
        if current_chat_id == chat_id:
            self._update_chat_id_display(chat_id)

        try:
            if getattr(self, "chat_manager", None):
                self.chat_manager.set_current_chat(chat_id, force_reload=True)
            self._update_chat_id_display(chat_id)
            for action in getattr(self, "_recent_chat_actions", []):
                action.setChecked(action.data() == chat_id)
            try:
                from distr.core.settings import load_settings_from_db, save_settings_to_db

                settings = load_settings_from_db()
                settings["last_chat_id"] = chat_id
                settings["agent_current_chat_id"] = chat_id
                save_settings_to_db(settings)
            except Exception as settings_error:
                logger.warning(
                    "Oracle menu: could not persist selected chat %s: %s",
                    chat_id,
                    settings_error,
                )
            signal_manager.web_load_chat_in_agent_requested.emit(chat_id)
            logger.info("Oracle menu: loading chat %s into agent", chat_id)
        except Exception as e:
            logger.error("Oracle menu: failed to load chat %s: %s", chat_id, e, exc_info=True)

    def _rebuild_recent_action_menu_items(self) -> None:
        """Refresh the ten most recent actions for quick playback."""
        if not getattr(self, "actions_submenu", None):
            return

        self._update_recording_menu_state()

        for action in self._recent_action_actions:
            self.actions_submenu.removeAction(action)
            action.deleteLater()
        self._recent_action_actions.clear()

        try:
            recent_actions = get_recent_actions_for_menu(RECENT_ACTIONS_MENU_LIMIT)
        except Exception as e:
            logger.error("Failed to load recent actions for menu: %s", e)
            recent_actions = []

        self._recent_actions_separator.setVisible(bool(recent_actions))

        eula_accepted = bool((getattr(self, "settings", None) or {}).get("accepted_eula", False))

        for action_id, title, playable in recent_actions:
            item = QAction(title, self.actions_submenu)
            item.setEnabled(eula_accepted and playable)
            if not playable:
                item.setToolTip("This action cannot be played from the menu")
            item.triggered.connect(
                lambda checked=False, aid=action_id: self._play_action_from_menu(aid)
            )
            self.actions_submenu.addAction(item)
            self._recent_action_actions.append(item)

    def _play_action_from_menu(self, action_id: int) -> None:
        """Run a saved action (same path as the Actions page play button)."""
        if not self._check_eula_accepted():
            return

        try:
            with get_session() as session:
                action = session.query(Action).filter(Action.id == action_id).first()
                if not action:
                    logger.warning("Oracle menu: action %s not found", action_id)
                    return
                if not action_is_playable(action):
                    logger.warning("Oracle menu: action %s is not playable", action_id)
                    return
                action.last_run_date = datetime.now(timezone.utc)
                play_name = resolve_action_play_name(
                    action.id,
                    action.title,
                    action.additional_trigger_words,
                )
                session.commit()

            signal_manager.play_action_by_name.emit(play_name)
            logger.info("Oracle menu: playing action %s (%s)", action_id, play_name)
        except Exception as e:
            logger.error(
                "Oracle menu: failed to play action %s: %s",
                action_id,
                e,
                exc_info=True,
            )

    def _is_recording_active(self):
        """Check if action recording is currently active (via headless recorder host on app)."""
        try:
            app = QApplication.instance()
            if not app or not getattr(app, 'recorder_host', None):
                return False
            rp = getattr(app.recorder_host, 'recorder_process', None)
            if not rp:
                return False
            is_alive = rp.is_alive()
            return bool(is_alive) if is_alive is not None else False
        except (AttributeError, RuntimeError, TypeError):
            pass
        return False

    def _update_tray_icon(self):
        """Update tray icon based on current state (recording > listening > disabled)"""
        if not hasattr(self, 'tray_icon') or not self.tray_icon:
            return

        # macOS: defer setIcon out of signal handlers to avoid AppKit abort
        if sys.platform == 'darwin':
            from PySide6.QtCore import QTimer
            QTimer.singleShot(0, self._do_update_tray_icon)
        else:
            self._do_update_tray_icon()

    def _do_update_tray_icon(self):
        """Actual tray icon update (must run on main Qt thread)."""
        if not hasattr(self, 'tray_icon') or not self.tray_icon:
            return

        # Priority: recording > listening state
        if self._is_recording_active():
            icon_path = os.path.join(ICONS_DIR, "tray-recording.png")
        elif self.is_listening:
            icon_path = os.path.join(ICONS_DIR, "tray.png")
        else:
            icon_path = os.path.join(ICONS_DIR, "tray-disabled.png")

        icon = QtGui.QIcon(icon_path)
        self.tray_icon.setIcon(icon)
        logger.debug(f"Updated tray icon to: {os.path.basename(icon_path)} (recording={self._is_recording_active()}, listening={self.is_listening})")

    def _on_tray_icon_activated(self, reason):
        """Handle tray icon activation (click events)."""
        from PySide6.QtWidgets import QSystemTrayIcon
        from PySide6.QtCore import QTimer

        if reason in (
            QSystemTrayIcon.ActivationReason.Context,
            QSystemTrayIcon.ActivationReason.Trigger,
        ):
            remember_frontmost_app_if_external()

        # If recording was just stopped, ignore this click (don't show menu)
        if self._recording_just_stopped:
            logger.info("Tray icon clicked right after stopping recording - ignoring (no menu shown)")
            self._recording_just_stopped = False
            original_menu = self.tray_icon.contextMenu()
            # macOS: defer menu manipulation out of the activation handler to avoid AppKit abort
            if sys.platform == 'darwin':
                QTimer.singleShot(0, lambda: self.tray_icon.setContextMenu(None))
                QTimer.singleShot(100, lambda: self.tray_icon.setContextMenu(original_menu) if original_menu else None)
            else:
                self.tray_icon.setContextMenu(None)
                QTimer.singleShot(100, lambda: self.tray_icon.setContextMenu(original_menu) if original_menu else None)
            return

        # If recording is active, stop it on ANY click (left or right)
        if self._is_recording_active():
            logger.info("Tray icon clicked while recording - stopping recording (no menu shown)")
            original_menu = self.tray_icon.contextMenu()
            if sys.platform == 'darwin':
                QTimer.singleShot(0, lambda: self.tray_icon.setContextMenu(None))
                self.stop_recording_action_handler()
                self._recording_just_stopped = True
                QTimer.singleShot(100, lambda: self.tray_icon.setContextMenu(original_menu) if original_menu else None)
            else:
                self.tray_icon.setContextMenu(None)
                self.stop_recording_action_handler()
                self._recording_just_stopped = True
                QTimer.singleShot(100, lambda: self.tray_icon.setContextMenu(original_menu) if original_menu else None)
            return

        # Windows: left-click on tray should also show the context menu
        # (Qt only auto-shows it on right-click; Windows users expect left-click too)
        if sys.platform == 'win32' and reason == QSystemTrayIcon.ActivationReason.Trigger:
            if self.menu:
                self._update_recording_menu_state()
                geo = self.tray_icon.geometry()
                self.menu.popup(geo.topLeft())

    def create_tray_icon(self):
        """Create and configure the system tray icon"""
        self._update_tray_icon()
        try:
            self.tray_icon.activated.disconnect(self._on_tray_icon_activated)
        except TypeError:
            pass
        # macOS: Qt6/AppKit crashes with an uncaught NSException when
        # activated is connected while a context menu is also set.
        # Rely on Qt's native NSStatusItem menu handling instead.
        if sys.platform != 'darwin':
            self.tray_icon.activated.connect(self._on_tray_icon_activated)
        if self.menu:
            self.tray_icon.setContextMenu(self.menu)
        self.tray_icon.show()

    def _is_oracle_skin_active(self) -> bool:
        return bool(
            hasattr(self, "_skin_config")
            and self._skin_config is not None
            and getattr(self._skin_config, "type", None) == "oracle"
        )

    def _current_skin_folder(self) -> str:
        folder = getattr(self, "_skin_folder", None)
        if folder and str(folder).strip():
            return str(folder).strip().lower()
        return "oracle"

    def _update_skin_submenu_items(self) -> None:
        if not getattr(self, "skin_submenu", None):
            return
        skin_name = self._get_skin_display_name()
        is_oracle = self._is_oracle_skin_active()
        if self.isVisible():
            self.toggle_visibility_skin_action.setText(f"Hide {skin_name}")
        else:
            self.toggle_visibility_skin_action.setText(f"Show {skin_name}")
        self.skin_prev_action.setVisible(not is_oracle)
        self.skin_next_action.setVisible(not is_oracle)
        self.oracle_prev_bg_action.setVisible(is_oracle)
        self.oracle_next_bg_action.setVisible(is_oracle)
        self._rebuild_skin_list_menu_items()

    def _rebuild_skin_list_menu_items(self) -> None:
        if not getattr(self, "skin_submenu", None):
            return

        for action in self._skin_menu_actions:
            self._skins_action_group.removeAction(action)
            self.skin_submenu.removeAction(action)
            action.deleteLater()
        self._skin_menu_actions.clear()

        try:
            skins = get_available_skins_for_menu()
        except Exception as e:
            logger.error("Failed to load skins for menu: %s", e)
            skins = [("oracle", "Oracle")]

        previous_signature = getattr(self, "_last_skin_menu_signature", None)
        self._last_skin_menu_signature = list(skins)

        self._skin_list_separator.setVisible(bool(skins))
        current_folder = self._current_skin_folder()
        raw_settings = getattr(self, "settings", None)
        settings_map = raw_settings if isinstance(raw_settings, dict) else {}
        eula_accepted = bool(settings_map.get("accepted_eula", False))

        skin_select_modifier = str(
            settings_map.get(
                "skin_select_hotkey_modifier",
                HOTKEY_DEFAULTS["skin_select_hotkey_modifier"],
            )
        )

        for index, (folder_name, label) in enumerate(skins, start=1):
            item = QAction(label, self.skin_submenu)
            item.setCheckable(True)
            item.setChecked(folder_name.lower() == current_folder)
            item.setEnabled(eula_accepted)
            item.setActionGroup(self._skins_action_group)
            if index <= 9:
                _apply_menu_shortcut(item, skin_select_modifier, str(index))
            item.triggered.connect(
                lambda checked=False, skin=folder_name: self._activate_skin_from_menu(skin)
            )
            self.skin_submenu.addAction(item)
            self._skin_menu_actions.append(item)

        # On macOS, QSystemTrayIcon caches an NSMenu snapshot of submenus; re-bind
        # the tray context menu whenever the discovered skin list actually changes.
        if (
            previous_signature is not None
            and previous_signature != skins
            and platform.system() == "Darwin"
            and getattr(self, "tray_icon", None) is not None
            and getattr(self, "menu", None) is not None
            and not self.skin_submenu.isVisible()
        ):
            self.tray_icon.setContextMenu(self.menu)

    def _activate_skin_from_menu(self, skin_folder: str) -> None:
        if not self._check_eula_accepted():
            return
        target = (skin_folder or "").strip()
        if not target:
            return
        if target.lower() == self._current_skin_folder():
            return
        from distr.core.services.settings_service import update_oracle_skin
        update_oracle_skin(target)
        logger.info("Oracle menu: activated skin %s", target)

    def _skin_previous_from_menu(self) -> None:
        if not self._check_eula_accepted():
            return
        if self._is_oracle_skin_active():
            self.cycle_oracle_previous()
        else:
            self._cycle_avatar_skin(-1)

    def _skin_next_from_menu(self) -> None:
        if not self._check_eula_accepted():
            return
        if self._is_oracle_skin_active():
            self.cycle_oracle()
        else:
            self._cycle_avatar_skin(1)

    def _oracle_background_previous_from_menu(self) -> None:
        if not self._check_eula_accepted():
            return
        self.cycle_oracle_previous()

    def _oracle_background_next_from_menu(self) -> None:
        if not self._check_eula_accepted():
            return
        self.cycle_oracle()

    def _refresh_voice_processing_menu_state(self) -> None:
        from distr.core.audio.voice_processing import voice_processing_enabled

        action = getattr(self, "voice_processing_action", None)
        if action is not None:
            mode = (load_settings_from_db() or {}).get("voice_processing_mode", "auto")
            action.setChecked(voice_processing_enabled(self.is_hands_free, mode))

    def _toggle_voice_processing_from_menu(self, checked: bool) -> None:
        if not self._check_eula_accepted():
            self._refresh_voice_processing_menu_state()
            return
        from distr.core.utils import save_settings_to_db

        mode = "on" if checked else "off"
        save_settings_to_db({"voice_processing_mode": mode})
        app = QtWidgets.QApplication.instance()
        if app is not None and hasattr(app, "settings") and isinstance(app.settings, dict):
            app.settings["voice_processing_mode"] = mode
        if app is not None and hasattr(app, "_send_command_to_agent"):
            app._send_command_to_agent("set_voice_processing", {"mode": mode})

    def _refresh_voice_player_menu_state(self) -> None:
        """Reflect the active skin's switch and gate the size actions on it."""
        try:
            from distr.core import appearance

            enabled = bool(appearance.player_enabled_for_skin())
            self.voice_player_action.setChecked(enabled)
            self.voice_player_increase_action.setEnabled(enabled)
            self.voice_player_decrease_action.setEnabled(enabled)
            # Labels stay as plain "Increase Size" / "Decrease Size", matching
            # the avatar entries. The current width is not read into the menu.
        except Exception as error:
            logging.debug("voice player menu refresh failed: %s", error)

    def _toggle_voice_player_from_menu(self) -> None:
        if not self._check_eula_accepted():
            return
        try:
            from distr.core import appearance

            appearance.set_player_enabled(bool(self.voice_player_action.isChecked()))
            self._refresh_voice_player_menu_state()
        except Exception as error:
            logging.warning("voice player toggle from menu failed: %s", error)

    def _voice_player_increase_size_from_menu(self) -> None:
        if not self._check_eula_accepted():
            return
        try:
            from distr.core import appearance

            appearance.increase_player_size()
            self._refresh_voice_player_menu_state()
        except Exception as error:
            logging.warning("voice player size increase failed: %s", error)

    def _voice_player_decrease_size_from_menu(self) -> None:
        if not self._check_eula_accepted():
            return
        try:
            from distr.core import appearance

            appearance.decrease_player_size()
            self._refresh_voice_player_menu_state()
        except Exception as error:
            logging.warning("voice player size decrease failed: %s", error)

    def _skin_decrease_size_from_menu(self) -> None:
        if not self._check_eula_accepted():
            return
        if hasattr(self, "_adjust_oracle_size_from_hotkey"):
            self._adjust_oracle_size_from_hotkey(-1)

    def _skin_increase_size_from_menu(self) -> None:
        if not self._check_eula_accepted():
            return
        if hasattr(self, "_adjust_oracle_size_from_hotkey"):
            self._adjust_oracle_size_from_hotkey(1)

    def _rebuild_snippet_menu_items(self) -> None:
        if not getattr(self, "snippets_submenu", None):
            return

        for action in self._snippet_menu_actions:
            self.snippets_submenu.removeAction(action)
            action.deleteLater()
        self._snippet_menu_actions.clear()

        try:
            snippets = get_snippets_for_menu()
        except Exception as e:
            logger.error("Failed to load snippets for menu: %s", e)
            snippets = []

        self._snippets_list_separator.setVisible(bool(snippets))
        eula_accepted = bool((getattr(self, "settings", None) or {}).get("accepted_eula", False))

        for snippet_id, title, remote_hotkey in snippets:
            # Show configured hotkeys for reference only. Do not bind QAction shortcuts:
            # ctrl+shift+1/2/3 defaults collide with the global pynput listener when the
            # menu item is clicked, causing a bare Cmd+V (or literal "v") instead of paste.
            menu_label = title
            shortcut_label = format_remote_hotkey_display(remote_hotkey)
            if shortcut_label:
                menu_label = f"{title}\t{shortcut_label}"
            item = QAction(menu_label, self.snippets_submenu)
            item.setEnabled(eula_accepted)
            item.setShortcut(QKeySequence())
            item.setShortcutVisibleInContextMenu(False)
            item.triggered.connect(
                lambda checked=False, sid=snippet_id: self._paste_snippet_from_menu(sid)
            )
            self.snippets_submenu.addAction(item)
            self._snippet_menu_actions.append(item)

    def _paste_snippet_from_menu(self, snippet_id: int) -> None:
        if not self._check_eula_accepted():
            return
        remember_frontmost_app_if_external()
        if hasattr(self, "_paste_snippet_by_hotkey"):
            self._paste_snippet_by_hotkey(int(snippet_id), restore_focus=True)

    def _rebuild_automation_menu_items(self) -> None:
        if not getattr(self, "automations_submenu", None):
            return

        for action in self._automation_menu_actions:
            self.automations_submenu.removeAction(action)
            action.deleteLater()
        self._automation_menu_actions.clear()

        try:
            automations = get_automations_for_menu()
        except Exception as e:
            logger.error("Failed to load automations for menu: %s", e)
            automations = []

        self._automations_list_separator.setVisible(bool(automations))
        eula_accepted = bool((getattr(self, "settings", None) or {}).get("accepted_eula", False))

        for automation_id, title, enabled in automations:
            item = QAction(title, self.automations_submenu)
            item.setCheckable(True)
            item.setChecked(enabled)
            item.setEnabled(eula_accepted and automation_id.startswith("auto_"))
            if not automation_id.startswith("auto_"):
                item.setToolTip("Restart DecisionsAI to migrate this automation before changing it")
            item.triggered.connect(
                lambda checked, aid=automation_id: self._toggle_automation_from_menu(aid, checked)
            )
            self.automations_submenu.addAction(item)
            self._automation_menu_actions.append(item)

    def _rebuild_development_menu_items(self) -> None:
        if not getattr(self, "development_submenu", None):
            return
        for action in self._development_thread_actions:
            self.development_submenu.removeAction(action)
            action.deleteLater()
        self._development_thread_actions.clear()
        try:
            threads = get_recent_development_threads_for_menu()
        except Exception as exc:
            logger.error("Failed to load Development threads for menu: %s", exc)
            threads = []
        threads = threads[:5]
        self._recent_development_separator.setVisible(bool(threads))
        for chat_id, title in threads:
            item = QAction(title, self.development_submenu)
            item.triggered.connect(
                lambda checked=False, cid=chat_id: self._open_web_url(f"/development/threads/{int(cid)}/")
            )
            self.development_submenu.addAction(item)
            self._development_thread_actions.append(item)

    def _rebuild_pinned_development_menu_items(self) -> None:
        if not getattr(self, "pinned_development_submenu", None):
            return
        for action in self._pinned_development_thread_actions:
            self.pinned_development_submenu.removeAction(action)
            action.deleteLater()
        self._pinned_development_thread_actions.clear()
        try:
            threads = get_pinned_development_threads_for_menu()
        except Exception as exc:
            logger.error("Failed to load pinned Development threads for menu: %s", exc)
            threads = []
        self.pinned_development_menu_action.setVisible(bool(threads))
        if not threads:
            return
        for chat_id, title in threads:
            item = QAction(title, self.pinned_development_submenu)
            item.triggered.connect(
                lambda checked=False, cid=chat_id: self._open_web_url(
                    f"/development/threads/{int(cid)}/"
                )
            )
            self.pinned_development_submenu.addAction(item)
            self._pinned_development_thread_actions.append(item)

    def _refresh_development_menu_visibility(self) -> None:
        """Hide Pinned Threads before the Development submenu is painted."""
        try:
            has_pinned_threads = bool(get_pinned_development_threads_for_menu(limit=1))
        except Exception as exc:
            logger.error("Failed to refresh pinned Development tray visibility: %s", exc)
            has_pinned_threads = False
        self.pinned_development_menu_action.setVisible(has_pinned_threads)

    def _toggle_automation_from_menu(self, automation_id: str, enabled: bool) -> None:
        try:
            if self._check_eula_accepted():
                update_automation(automation_id, status="active" if enabled else "paused")
        except Exception:
            logger.exception("Oracle menu: failed to toggle automation %s", automation_id)
        finally:
            self._rebuild_automation_menu_items()

    def _rebuild_kanban_menu_items(self) -> None:
        if not getattr(self, "kanban_submenu", None):
            return

        whatsapp_enabled = is_whatsapp_enabled_in_settings()
        self.kanban_menu_action.setVisible(True)
        self.kanban_manage_messages_action.setVisible(True)
        self.kanban_sync_messages_action.setVisible(whatsapp_enabled)

    def _sync_whatsapp_messages_from_menu(self) -> None:
        """Pull WhatsApp relay messages and speak how many new ones arrived."""
        if not self._check_eula_accepted():
            return
        try:
            from distr.core.kanban.whatsapp_relay_sync import sync_whatsapp_from_relay_and_announce

            result = sync_whatsapp_from_relay_and_announce(mark_processed=False)
            logger.info("Oracle menu: WhatsApp sync result %s", result)
        except Exception as e:
            logger.error("Oracle menu: WhatsApp sync failed: %s", e, exc_info=True)
            try:
                from distr.core.signals import speak_text_directly_event_queue

                speak_text_directly_event_queue("WhatsApp sync failed.")
            except Exception:
                pass

    def _open_kanban_board_from_menu(
        self,
        source: str,
        board_key: str,
        external_url: str = "",
    ) -> None:
        if not self._check_eula_accepted():
            return
        src = (source or "database").strip().lower()
        key = (board_key or "").strip()
        if not key:
            return
        provider = src if src in ("jira", "trello") else "decisions"
        self._open_web_url(
            f"/development/boards/{quote(provider, safe='')}/{quote(key, safe='')}/kanban/?view=list"
        )

    def toggle_visibility(self):
        skin_name = self._get_skin_display_name()
        if self.isVisible():
            self.hide_oracle()
            new_text = f"Show {skin_name}"
        else:
            self.show_oracle()
            new_text = f"Hide {skin_name}"
        if getattr(self, "toggle_visibility_skin_action", None):
            self.toggle_visibility_skin_action.setText(new_text)

    def _change_skin_action(self):
        """Handle 'Change {skin}' menu item.
        
        Oracle skins: cycle through GIF backgrounds.
        Avatar skins: open the Skins tab in Preferences.
        """
        if not self._check_eula_accepted():
            return
        if hasattr(self, '_skin_config') and self._skin_config and self._skin_config.type == "oracle":
            self.cycle_oracle()
        else:
            self._open_web_url("/settings#skins")

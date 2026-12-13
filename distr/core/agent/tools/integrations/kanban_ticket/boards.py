"""BoardActionsMixin methods for KanbanTicketTool."""
import html
import json
import logging
import os
import re
import shutil
import unicodedata
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional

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

from ._runtime import kt as _kt
from .helpers import (
    AWAITING_APPROVAL_MARK,
    WHATSAPP_WORK_KEYWORDS,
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

logger = logging.getLogger("distr.core.agent.tools.integrations.kanban_ticket")


class BoardActionsMixin:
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
        return None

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
        if not board_id and not (board_name or "").strip():
            return voice_then_reference(
                "Please specify which board to delete by name or ID.",
                "Error: board_id or board_name is required for delete_board (refusing to delete the active board by default).",
            )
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
        _kt().webbrowser.open(url)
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
        from distr.core.kanban.scope import set_active_board

        with self._get_session() as s:
            _project, board = set_active_board(s, int(board_id))
            if board is not None:
                s.commit()
                self._last_board_id = int(board.id)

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

"""ExternalKanbanMixin methods for KanbanTicketTool."""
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


class ExternalKanbanMixin:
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
                # name so a board like 'STK board' resolves for "SpoorTrack".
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
            return None, lists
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

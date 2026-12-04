"""TicketCrudMixin methods for KanbanTicketTool."""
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


class TicketCrudMixin:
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

    def _action_delete_ticket(self, ticket_id) -> str:
        if not ticket_id:
            return voice_then_reference(
                "I need a ticket number to delete that.",
                "No ticket ID provided.",
            )
        from distr.core.db import Chat
        from distr.core.db.kanban import KanbanTicket, KanbanTicketAuditEntry, ProjectExecutionSession
        from distr.core.db.orchestrator import (
            OrchestratorCorrectionAttempt,
            OrchestratorEvent,
            OrchestratorValidationRecord,
        )
        from distr.core.db.workflow import AutoWorkflowRun, DevelopmentWorkItem

        board_id = None
        with self._get_session() as s:
            t = orm_get_by_id(s, KanbanTicket, ticket_id)
            if not t:
                return voice_then_reference(
                    "I could not find that ticket.",
                    f"Ticket #{ticket_id} not found.",
                )
            title = t.title
            board_id = t.lane.board_id if t.lane else None
            linked_chat_id = int(t.source_chat_id) if t.source_chat_id is not None else None

            s.query(ProjectExecutionSession).filter(
                ProjectExecutionSession.ticket_id == ticket_id
            ).update({ProjectExecutionSession.ticket_id: None}, synchronize_session=False)
            s.query(OrchestratorEvent).filter(
                OrchestratorEvent.ticket_id == ticket_id
            ).update({OrchestratorEvent.ticket_id: None}, synchronize_session=False)
            s.query(OrchestratorValidationRecord).filter(
                OrchestratorValidationRecord.ticket_id == ticket_id
            ).update({OrchestratorValidationRecord.ticket_id: None}, synchronize_session=False)
            s.query(OrchestratorCorrectionAttempt).filter(
                OrchestratorCorrectionAttempt.ticket_id == ticket_id
            ).update({OrchestratorCorrectionAttempt.ticket_id: None}, synchronize_session=False)
            s.query(AutoWorkflowRun).filter(
                AutoWorkflowRun.ticket_id == ticket_id
            ).update({AutoWorkflowRun.ticket_id: None}, synchronize_session=False)
            s.query(KanbanTicket).filter(
                KanbanTicket.parent_ticket_id == ticket_id
            ).update({KanbanTicket.parent_ticket_id: None}, synchronize_session=False)
            s.query(KanbanTicketAuditEntry).filter(
                KanbanTicketAuditEntry.ticket_id == ticket_id
            ).delete(synchronize_session=False)

            if linked_chat_id:
                work_item = (
                    s.query(DevelopmentWorkItem)
                    .filter(DevelopmentWorkItem.chat_id == linked_chat_id)
                    .first()
                )
                if work_item is not None:
                    work_item.identity_key = f"chat:{linked_chat_id}"
                    work_item.local_ticket_id = None
                    work_item.ticket_key = None
                    work_item.ticket_lane = None
                linked_chat = s.get(Chat, linked_chat_id)
                if linked_chat is not None:
                    try:
                        params = json.loads(linked_chat.params or "{}")
                    except (TypeError, ValueError, json.JSONDecodeError):
                        params = {}
                    development = params.get("development") if isinstance(params.get("development"), dict) else {}
                    development["ticket_id"] = None
                    for key in ("board_ticket_key", "board_ticket_title", "board_ticket_lane"):
                        development.pop(key, None)
                    params["development"] = development
                    linked_chat.params = json.dumps(params)

            s.delete(t)
        try:
            from distr.core.kanban.realtime import publish_kanban_changed

            publish_kanban_changed("ticket_deleted", board_id=board_id, ticket_id=int(ticket_id))
        except Exception:
            pass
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
        user_confirmed_complete: bool = False,
    ) -> str:
        ticket_id, lane_name = parse_move_ticket_instruction(text, ticket_id, lane_name)
        if ticket_id:
            self._last_ticket_id = ticket_id
        has_board_hint = bool(target_board_name or target_board_id or board_name or board_id or str(text or "").strip())
        if not ticket_id or (not lane_name and not has_board_hint):
            return missing_move_ticket_params_error(ticket_id, lane_name, text)
        from distr.core.kanban.lane_history import is_complete_lane_name, record_lane_change

        if is_complete_lane_name(lane_name) and not user_confirmed_complete:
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
            if is_complete_lane_name(new_lane.name) and not user_confirmed_complete:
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
                lane_actor = "user_confirmed" if (user_confirmed_complete and is_complete_lane_name(new_lane.name)) else "tool"
                record_lane_change(
                    s, int(t.id),
                    from_lane=old_lane_name if old_lane else None, to_lane=new_lane.name,
                    actor=lane_actor, reason=(reason or "").strip() or ("user_confirmed_complete" if lane_actor == "user_confirmed" else "tool_move"), source="kanban_ticket_tool", publish_change=False,
                )
            t.lane_id = new_lane.id
            t.position = max_pos + 1
            t.modified_date = datetime.utcnow()
            old_board_name = old_board.name if old_board else "unknown"
            moved_lane_name = new_lane.name
            moved_board_name = target_board.name
        self._publish_ticket_move(ticket_id, old_board_id, target_board_id)
        from distr.core.kanban.ticket_work_thread import apply_ticket_lane_time

        timer_state = apply_ticket_lane_time(ticket_id, moved_lane_name)
        if user_confirmed_complete and is_complete_lane_name(moved_lane_name):
            # Force-pause any running thread timer on explicit user completion confirmation.
            try:
                from distr.core.kanban.ticket_work_thread import _existing_ticket_thread
                from distr.core.workflow.development_control import pause_thread_time

                thread_id = _existing_ticket_thread(ticket_id)
                if thread_id:
                    pause_thread_time(int(thread_id))
                    timer_state = "paused"
            except Exception:
                logger.debug("Could not pause thread timer on confirmed ticket completion", exc_info=True)
        timer_note = " and stopped its timer" if timer_state == "paused" else (" and started its timer" if timer_state == "started" else "")
        return voice_then_reference(
            f"I moved that ticket to {moved_board_name}, in {moved_lane_name}{timer_note}.",
            (
                f"Moved ticket #{ticket_id} from '{old_board_name}' / '{old_lane_name}' "
                f"to '{moved_board_name}' / '{moved_lane_name}' (timer: {timer_state})."
            ),
        )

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

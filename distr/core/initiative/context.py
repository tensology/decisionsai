import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

logger = logging.getLogger("distr.core.initiative.service")


@dataclass
class ContextBundle:
    chat_history: list = field(default_factory=list)
    scheduled_sessions: list = field(default_factory=list)
    kanban_summary: list = field(default_factory=list)
    board_notes: list = field(default_factory=list)
    stuck_tasks: list = field(default_factory=list)
    unfinished_workflows: list = field(default_factory=list)
    active_project: dict = field(default_factory=dict)
    available_tools: list = field(default_factory=list)
    skills: list = field(default_factory=list)
    recent_audit: list = field(default_factory=list)
    developer_context: dict = field(default_factory=dict)
    developer_context_text: str = ""
    work_scan: dict = field(default_factory=dict)
    pending_work_requests: list = field(default_factory=list)
    initiative_settings: dict = field(default_factory=dict)
    current_datetime: str = ""
    situational: dict = field(default_factory=dict)
    project_oversight: dict = field(default_factory=dict)
    # R8 memory files — trimmed for LLM (not full AGENT/USER/MEMORY bodies)
    memory_agent: str = ""
    memory_user: str = ""
    memory_long_term: str = ""


class ContextAssembler:
    def __init__(self) -> None:
        self._available_tools_cache: list | None = None
        self._available_tools_cached_at = 0.0

    def build(self, settings: dict) -> ContextBundle:
        now = datetime.utcnow()

        # --- chat_history ---
        chat_history = []
        try:
            chat_history = self._fetch_chat_history(settings)
        except Exception:
            logger.warning("ContextAssembler: failed to fetch chat history", exc_info=True)

        # --- scheduled_sessions ---
        scheduled_sessions = []
        try:
            scheduled_sessions = self._fetch_scheduled_sessions()
        except Exception:
            logger.warning("ContextAssembler: failed to fetch scheduled sessions", exc_info=True)

        # --- kanban_summary ---
        kanban_summary = []
        try:
            kanban_summary = self._fetch_kanban_summary(now)
        except Exception:
            logger.warning("ContextAssembler: failed to fetch ticket board summary", exc_info=True)

        # --- board_notes ---
        board_notes = []
        try:
            board_notes = self._fetch_board_notes()
        except Exception:
            logger.warning("ContextAssembler: failed to fetch ticket board notes", exc_info=True)

        # --- stuck_tasks ---
        stuck_tasks = []
        try:
            stuck_tasks = self._fetch_stuck_tasks(now)
        except Exception:
            logger.warning("ContextAssembler: failed to fetch stuck tasks", exc_info=True)

        # --- unfinished_workflows ---
        unfinished_workflows = []
        try:
            unfinished_workflows = self._fetch_unfinished_workflows(now)
        except Exception:
            logger.warning("ContextAssembler: failed to fetch unfinished workflows", exc_info=True)

        # --- active_project ---
        active_project = {}
        try:
            active_project = self._fetch_active_project()
        except Exception:
            logger.warning("ContextAssembler: failed to fetch active project", exc_info=True)

        # --- available_tools ---
        available_tools = []
        try:
            available_tools = self._fetch_available_tools()
        except Exception:
            logger.warning("ContextAssembler: failed to fetch available tools", exc_info=True)

        # --- skills ---
        skills = []
        try:
            skills = self._fetch_skills()
        except Exception:
            logger.warning("ContextAssembler: failed to fetch skills", exc_info=True)

        # --- recent_audit ---
        recent_audit = []
        try:
            recent_audit = self._fetch_recent_audit(settings)
        except Exception:
            logger.warning("ContextAssembler: failed to fetch recent audit", exc_info=True)

        developer_context = {}
        developer_context_text = ""
        try:
            from distr.core.developer_context import build_developer_context

            work_ctx = build_developer_context(settings=settings)
            developer_context = work_ctx.to_dict()
            developer_context_text = work_ctx.to_prompt_text(max_chars=2200)
        except Exception:
            logger.warning("ContextAssembler: failed to fetch developer workflow context", exc_info=True)

        work_scan = {}
        try:
            from distr.core.initiative.work_scanner import build_work_scan

            work_scan = build_work_scan(settings)
            try:
                from distr.core.orchestrator_daily_triage import build_daily_triage

                work_scan["orchestrator_triage"] = build_daily_triage(
                    work_scan=work_scan,
                    developer_context=developer_context,
                    recent_events=[],
                )
            except Exception:
                logger.warning("ContextAssembler: failed to build Hermes daily triage", exc_info=True)
        except Exception:
            logger.warning("ContextAssembler: failed to scan actionable work sources", exc_info=True)

        memory_agent, memory_user, memory_long_term = "", "", ""
        try:
            memory_agent, memory_user, memory_long_term = self._fetch_memory_snippets()
        except Exception:
            logger.warning("ContextAssembler: failed to load memory file snippets", exc_info=True)

        pending_work_requests: list = []
        try:
            from distr.core.tensology_client import fetch_pending_work_requests

            pending_work_requests = fetch_pending_work_requests()
        except Exception:
            logger.debug("ContextAssembler: pending work requests fetch failed", exc_info=True)

        situational: dict = {}
        try:
            from distr.core.initiative.situational import build_situational

            waiting_runs = []
            try:
                waiting_runs = self._fetch_waiting_runs()
            except Exception:
                logger.debug("ContextAssembler: waiting runs fetch failed", exc_info=True)
            triage = (
                work_scan.get("orchestrator_triage")
                if isinstance(work_scan, dict)
                else {}
            )
            triage_candidates = triage.get("candidates") if isinstance(triage, dict) else []
            pending_decisions = [
                {"id": c.get("id"), "description": c.get("question") or c.get("title")}
                for c in (triage_candidates or [])
                if isinstance(c, dict)
            ]

            situational = build_situational(
                active_project=active_project,
                developer_context=developer_context,
                waiting_runs=waiting_runs,
                pending_decisions=pending_decisions,
            )
        except Exception:
            logger.warning("ContextAssembler: failed to build situational spine", exc_info=True)

        project_oversight = {}
        try:
            from distr.core.project_oversight import build_project_oversight
            project_oversight = build_project_oversight()
        except Exception:
            logger.warning('ContextAssembler: project oversight unavailable', exc_info=True)

        return ContextBundle(
            chat_history=chat_history,
            scheduled_sessions=scheduled_sessions,
            kanban_summary=kanban_summary,
            board_notes=board_notes,
            stuck_tasks=stuck_tasks,
            unfinished_workflows=unfinished_workflows,
            active_project=active_project,
            available_tools=available_tools,
            skills=skills,
            recent_audit=recent_audit,
            developer_context=developer_context,
            developer_context_text=developer_context_text,
            work_scan=work_scan,
            pending_work_requests=pending_work_requests,
            initiative_settings=settings,
            current_datetime=now.isoformat(),
            situational=situational,
            project_oversight=project_oversight,
            memory_agent=memory_agent,
            memory_user=memory_user,
            memory_long_term=memory_long_term,
        )

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _fetch_memory_snippets(self) -> tuple[str, str, str]:
        """Trimmed AGENT.md / USER.md / MEMORY.md for initiative context (R8)."""
        from distr.core.memory.files import (
            ensure_memory_files,
            load_context_snippets_for_llm,
            try_load_system_prompt_template,
        )

        tpl = try_load_system_prompt_template()
        ensure_memory_files(system_prompt_template=tpl)
        snippets = load_context_snippets_for_llm()
        return (
            snippets.get("agent") or "",
            snippets.get("user") or "",
            snippets.get("memory") or "",
        )

    def _fetch_chat_history(self, settings: dict) -> list:
        from distr.core.chat import ChatService

        chat_id = ChatService.get_current_chat_id()
        if not chat_id:
            return []

        messages = ChatService.get_chat_history(int(chat_id))
        # Keep last 20 messages
        messages = messages[-20:]

        # Truncate to 4000 chars keeping most recent messages
        result = []
        total_chars = 0
        for msg in reversed(messages):
            serialized = json.dumps(msg, ensure_ascii=False)
            if total_chars + len(serialized) > 4000:
                break
            result.append(msg)
            total_chars += len(serialized)

        result.reverse()
        return result

    def _fetch_scheduled_sessions(self) -> list:
        """Fetch scheduled workflows."""
        from distr.core.workflow.service import list_workflows
        workflows = list_workflows(workflow_type="scheduled")
        return [w for w in workflows if w.get("schedule_enabled")]

    def _fetch_kanban_summary(self, now: datetime) -> list:
        from distr.core.db.kanban import KanbanBoard, KanbanTicket
        from distr.core.db import get_session

        overdue_cutoff = now - timedelta(days=7)
        summary = []

        # Local boards
        with get_session() as session:
            boards = session.query(KanbanBoard).all()
            for board in boards:
                lanes_data = []
                total_tickets = 0
                overdue_tickets = 0

                for lane in board.lanes:
                    lane_tickets = (
                        session.query(KanbanTicket)
                        .filter(KanbanTicket.lane_id == lane.id)
                        .all()
                    )
                    lane_count = len(lane_tickets)
                    total_tickets += lane_count

                    for ticket in lane_tickets:
                        if ticket.created_date and ticket.created_date < overdue_cutoff:
                            overdue_tickets += 1

                    lanes_data.append({
                        "name": lane.name,
                        "ticket_count": lane_count,
                    })

                summary.append({
                    "board_id": board.id,
                    "board_name": board.name,
                    "source": "local",
                    "total_tickets": total_tickets,
                    "overdue_tickets": overdue_tickets,
                    "lanes": lanes_data,
                })

        # External boards (Trello/Jira) — just names, no ticket counts (too slow)
        try:
            import json as _json
            from distr.core.settings import load_settings_from_db
            settings = load_settings_from_db()
            raw = settings.get("connected_accounts") or "[]"
            accounts = _json.loads(raw) if isinstance(raw, str) else (raw if isinstance(raw, list) else [])
            for acct in accounts:
                provider = (acct.get("provider") or "").lower()
                if provider == "trello" and acct.get("api_key") and acct.get("api_token"):
                    try:
                        import requests
                        resp = requests.get(
                            "https://api.trello.com/1/members/me/boards",
                            params={"key": acct["api_key"], "token": acct["api_token"], "fields": "name,closed"},
                            timeout=5,
                        )
                        if resp.status_code == 200:
                            for b in resp.json():
                                if not b.get("closed", False):
                                    summary.append({"board_name": b["name"], "source": "trello", "board_id": b["id"]})
                    except Exception:
                        pass
                elif provider == "jira" and acct.get("email") and acct.get("api_token"):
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
                                f"https://{domain}/rest/agile/1.0/board",
                                params={"maxResults": 100},
                                auth=HTTPBasicAuth(acct["email"], acct["api_token"]),
                                headers={"Accept": "application/json"}, timeout=5,
                            )
                            if resp.status_code == 200:
                                for b in resp.json().get("values", []):
                                    location = b.get("location") or {}
                                    summary.append({
                                        "board_name": b["name"],
                                        "source": "jira",
                                        "board_id": str(b["id"]),
                                        "project_name": location.get("projectName") or "",
                                        "project_key": location.get("projectKey") or "",
                                    })
                    except Exception:
                        pass
        except Exception:
            pass

        return summary

    def _fetch_board_notes(self) -> list:
        from distr.core.kanban.board_notes import load_board_notes

        return load_board_notes()

    def _fetch_stuck_tasks(self, now: datetime) -> list:
        from distr.core.db.workflow import AutoWorkflow
        from distr.core.db import get_session

        stuck_cutoff = now - timedelta(minutes=30)
        result = []

        with get_session() as session:
            rows = (
                session.query(AutoWorkflow)
                .filter(
                    AutoWorkflow.status == "in_progress",
                    AutoWorkflow.modified_date < stuck_cutoff,
                )
                .all()
            )
            for r in rows:
                duration_minutes = int(
                    (now - r.modified_date).total_seconds() / 60
                )
                result.append({
                    "session_id": r.id,
                    "instruction": (r.name or "")[:200],
                    "duration_minutes": duration_minutes,
                })

        return result

    def _fetch_waiting_runs(self, limit: int = 8) -> list:
        """Live workflow runs that are waiting on a human, with what they need."""
        from distr.core.db import get_session
        from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun

        out: list = []
        with get_session() as session:
            rows = (
                session.query(AutoWorkflowRun, AutoWorkflow)
                .outerjoin(AutoWorkflow, AutoWorkflow.id == AutoWorkflowRun.workflow_id)
                .filter(AutoWorkflowRun.status == "waiting")
                .order_by(AutoWorkflowRun.started_at.desc())
                .limit(int(limit))
                .all()
            )
            for run, workflow in rows:
                try:
                    data = json.loads(run.run_data or "{}") or {}
                except Exception:
                    data = {}
                out.append({
                    "run_id": run.id,
                    "workflow": (getattr(workflow, "name", "") or f"Workflow {run.workflow_id}"),
                    "waiting_kind": str(data.get("waiting_kind") or ""),
                    "question": str(
                        data.get("worker_question") or data.get("waiting_prompt") or ""
                    ),
                })
        return out

    def _fetch_unfinished_workflows(self, now: datetime) -> list:
        from distr.core.db.workflow import AutoWorkflow
        from distr.core.db import get_session

        unfinished_cutoff = now - timedelta(hours=24)
        terminal_statuses = ("completed", "failed", "cancelled")
        result = []

        with get_session() as session:
            rows = (
                session.query(AutoWorkflow)
                .filter(
                    AutoWorkflow.status.notin_(terminal_statuses),
                    AutoWorkflow.created_date < unfinished_cutoff,
                )
                .all()
            )
            for r in rows:
                elapsed_hours = round(
                    (now - r.created_date).total_seconds() / 3600, 1
                )
                result.append({
                    "session_id": r.id,
                    "instruction": (r.name or "")[:200],
                    "elapsed_hours": elapsed_hours,
                })

        return result

    def _fetch_active_project(self) -> dict:
        """Fetch the currently active project with its context items and board info."""
        from distr.core.db.projects import Project, ProjectContextItem
        from distr.core.db import get_session

        with get_session() as session:
            project = session.query(Project).filter(Project.in_use == True).first()
            if not project:
                return {}

            context_items = (
                session.query(ProjectContextItem)
                .filter(ProjectContextItem.project_id == project.id)
                .all()
            )

            return {
                "id": project.id,
                "name": project.name or "",
                "description": project.description or "",
                "folder_location": project.folder_location or "",
                "provider": project.provider or "",
                "board_name": project.board_name or "",
                "trigger_words": project.additional_trigger_words or "[]",
                "startup_instructions": project.startup_instructions or "",
                "context_items": [
                    {"title": c.title, "content": (c.content or "")[:500]}
                    for c in context_items[:10]
                ],
            }

    def _fetch_available_tools(self) -> list:
        """Fetch a summary of available agent tools."""
        now = time.monotonic()
        if self._available_tools_cache is not None and now - self._available_tools_cached_at < 600:
            return list(self._available_tools_cache)
        try:
            from distr.core.agent.tools import load_tools
            tools = load_tools(
                chat_manager=None, use_navigation_tools=False,
                llm_service=None, tts_service=None,
                llm_model=None, event_queue=None,
                command_queue=None, confirmation_results_dict=None,
            )
            result = [
                {"name": t.name, "description": (t.description or "")[:100]}
                for t in tools[:30]
            ]
            self._available_tools_cache = result
            self._available_tools_cached_at = now
            return list(result)
        except Exception as e:
            logger.debug("_fetch_available_tools failed: %s", e)
            return []

    def _fetch_skills(self) -> list:
        """Fetch available skills from the skills directory."""
        import json
        from pathlib import Path

        project_root = Path(__file__).resolve().parent.parent.parent.parent.parent
        registry_file = project_root / "skills" / "skills_registry.json"
        if not registry_file.exists():
            return []
        try:
            registry = json.loads(registry_file.read_text(encoding="utf-8"))
            return [{"id": s.get("id", ""), "name": s.get("name", ""), "description": (s.get("description") or "")[:120]} for s in registry[:20]]
        except Exception:
            return []
        except Exception:
            pass
        return result

    def _fetch_recent_audit(self, settings: dict) -> list:
        """Fetch recent tool audit entries from the current chat."""
        from distr.core.db.workflow import AutoWorkflow, AutoWorkflowStep
        from distr.core.db import get_session

        with get_session() as session:
            from distr.core.workflow.development_threads import resolve_conversational_chat_id

            chat_id = resolve_conversational_chat_id(
                session,
                settings.get("agent_current_chat_id"),
                settings.get("last_chat_id"),
            )
            if not chat_id:
                return []
            # Find audit workflows for this chat
            audit_workflows = (
                session.query(AutoWorkflow)
                .filter(
                    AutoWorkflow.chat_id == int(chat_id),
                    AutoWorkflow.workflow_type == "audit",
                )
                .order_by(AutoWorkflow.modified_date.desc())
                .limit(3)
                .all()
            )
            result = []
            for w in audit_workflows:
                steps = (
                    session.query(AutoWorkflowStep)
                    .filter(AutoWorkflowStep.workflow_id == w.id)
                    .order_by(AutoWorkflowStep.position.desc())
                    .limit(10)
                    .all()
                )
                for st in steps:
                    result.append({
                        "tool": st.tool_used or st.name or "",
                        "status": st.status,
                        "result": (st.result or "")[:200],
                    })
            return result[:15]

    def build_compact_owner_context(self, max_chars: int = 600) -> str:
        """Return a short personal/project context blurb for the ambient assessor."""
        parts: list[str] = []
        try:
            from distr.core.settings import load_settings_from_db

            settings = load_settings_from_db() or {}
            active_proj = str(settings.get("active_project_name") or "").strip()
            if active_proj:
                parts.append(f"Active project: {active_proj}")
        except Exception:
            pass
        try:
            mem = self._fetch_memory_snippets()
            if isinstance(mem, dict):
                user_bio = str(mem.get("user") or "").strip()
                long_term = str(mem.get("long_term") or "").strip()
                if user_bio:
                    parts.append("Profile: " + " ".join(user_bio.split())[:240])
                if long_term:
                    parts.append("Recent focus: " + " ".join(long_term.split())[:260])
        except Exception:
            pass
        try:
            from distr.core.agent_groups import list_agents

            specialists = [
                f"{a['name']} ({' '.join(str(a.get('role') or '').split())[:50]})"
                for a in (list_agents() or [])
                if isinstance(a, dict) and not a.get("is_orchestrator") and str(a.get("role") or "").strip()
            ]
            if specialists:
                parts.append("Available specialists: " + ", ".join(specialists[:6]))
        except Exception:
            pass
        text = "\n".join(parts).strip()
        return text[:max_chars] if text else ""

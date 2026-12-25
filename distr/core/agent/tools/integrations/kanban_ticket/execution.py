"""ExecutionDispatchMixin methods for KanbanTicketTool."""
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


class ExecutionDispatchMixin:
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
            _user_msg = str(kwargs.get("last_user_message") or "").strip().lower()
            _explicit_retry = bool(
                kwargs.get("retry")
                or kwargs.get("confirm_retry")
                or kwargs.get("force_retry")
                or re.search(r"\b(retry|restart|resume|re-run|rerun|start|run|go|pick\s+up|try\s+again)\b", _user_msg)
            )
            error = ticket_execution_precondition_error(
                s, t.id, chat_id=current_chat_id(), failed_retry=_explicit_retry
            )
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

"""InitiativeNudgeMixin methods for InitiativeService."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import re
from typing import Any, Optional


from distr.core.human_engagement import (
    EngagementIntent,
    HumanEngagementService,
    human_project_label,
)

from ._runtime import svc as _svc
from .helpers import (
    DECISION_SUPPORT_PURPOSE,
    SENSITIVE_AUTO_EXECUTABLE_ACTIONS,
    _INTERNAL_PROMPT_RE,
    _InitiativeQtBridge,
    _USER_INSTRUCTION_RE,
    _WORKING_LANE_NAMES,
    _clean_telegram_line,
    _coerce_int,
    _coerce_int_list,
    _deliver_suggestion,
    _derive_initiative_action_context,
    _development_thread_for_action,
    _hash_initiative_payload,
    _initiative_approval_text,
    _initiative_context_line,
    _initiative_update_text,
    _is_development_chat,
    _lane_move_ask,
    _lane_move_done_line,
    _litellm_model,
    _maybe_suggest_from_desktop_awareness,
    _planner_ready_text,
    _planner_telegram_excerpt,
    _throwaway_action_text,
    _user_facing_instruction,
    build_initiative_boundaries,

)

logger = logging.getLogger("distr.core.initiative.service")


class InitiativeNudgeMixin:
    @staticmethod
    def _dt_age_s(value) -> float | None:
        if not value:
            return None
        try:
            if getattr(value, "tzinfo", None) is not None:
                value = value.replace(tzinfo=None)
            return max(0.0, (datetime.utcnow() - value).total_seconds())
        except Exception:
            return None

    @staticmethod
    def _short_label(value: str, max_len: int = 72) -> str:
        clean = re.sub(r"\s+", " ", str(value or "")).strip()
        if len(clean) <= max_len:
            return clean
        return clean[: max_len - 1].rsplit(" ", 1)[0].rstrip() + "…"

    @staticmethod
    def _packet(value) -> dict:
        if isinstance(value, dict):
            return value
        if not value:
            return {}
        try:
            data = json.loads(value)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _clean_summary_fragment(value: str, max_len: int = 150) -> str:
        from distr.core.agent.services.llm.text_utils import clean_text_for_tts
        from distr.core.comms import bound_complete_sentences, sanitize_owner_text

        clean = clean_text_for_tts(str(value or ""), spoken_prose=True)
        clean = sanitize_owner_text(clean, max_chars=max_len)
        return bound_complete_sentences(clean, max_chars=max_len).strip().strip(" -:")

    def _execution_backend_label(self, row, input_packet: dict, project) -> tuple[str, str]:
        candidates = [
            input_packet.get("source"),
            input_packet.get("surface"),
            input_packet.get("backend_id"),
            input_packet.get("backend"),
            getattr(row, "route_backend", ""),
            getattr(project, "coding_backend", ""),
        ]
        known = {
            "cursor": "Cursor",
            "codex": "Codex",
            "claude": "Claude",
            "claude_code": "Claude",
            "cline": "Cline",
            "opencode": "OpenCode",
            "claude-code": "Claude",
        }
        for candidate in candidates:
            key = re.sub(r"\s+", "_", str(candidate or "").strip().lower())
            if key in known:
                return known[key], key

        route_type = str(getattr(row, "route_type", "") or "").strip().lower()
        if route_type == "ide_bridge" or any(input_packet.get(k) for k in ("cwd", "folder", "chat_id")):
            return "the IDE session", "ide"
        return "the project session", "project"

    def _execution_project_label(self, row, input_packet: dict, project, surface: str) -> str:
        workspace_path = (
            input_packet.get("folder")
            or input_packet.get("cwd")
            or getattr(project, "folder_location", "")
            or getattr(project, "path", "")
            or ""
        )
        raw_name = (
            input_packet.get("project_name")
            or getattr(project, "name", "")
            or (f"project {getattr(row, 'project_id', '')}" if getattr(row, "project_id", None) else "")
        )
        return self._short_label(
            human_project_label(
                raw_name,
                workspace_path=workspace_path,
                surface=surface,
            )
        )

    def _execution_instruction_summary(self, row, input_packet: dict) -> str:
        from distr.core.agent.services.llm.text_utils import spoken_task_summary

        spoken = spoken_task_summary(
            _svc()._user_facing_instruction(input_packet.get("instruction")),
            ticket_title=str(input_packet.get("ticket_title") or input_packet.get("ticket_name") or ""),
            max_len=150,
        )
        if spoken:
            return spoken
        for key in ("prompt", "user_request", "request", "task", "message"):
            summary = self._clean_summary_fragment(_svc()._user_facing_instruction(input_packet.get(key, "")))
            if summary and not _INTERNAL_PROMPT_RE.search(summary):
                return summary
        return ""

    def _execution_result_summary(self, row, output_packet: dict) -> str:
        from distr.core.agent.services.llm.text_utils import spoken_result_summary
        from distr.core.comms import bound_complete_sentences, sanitize_owner_text

        human = self._execution_human_summary(row)
        if human:
            return bound_complete_sentences(
                sanitize_owner_text(spoken_result_summary(human, max_len=280), max_chars=280),
                max_chars=280,
            )
        for key in ("summary", "result", "message", "final_response", "output"):
            raw = spoken_result_summary(output_packet.get(key, ""), max_len=280)
            summary = bound_complete_sentences(sanitize_owner_text(raw, max_chars=280), max_chars=280)
            if summary:
                return summary
        raw_err = spoken_result_summary(getattr(row, "error", ""), max_len=240)
        return bound_complete_sentences(sanitize_owner_text(raw_err, max_chars=240), max_chars=240)

    def _execution_human_summary(self, row) -> str:
        """Prefer the workflow''s recorded human summary over raw CLI narration."""
        run_id = getattr(row, "run_id", None)
        if not run_id:
            return ""
        try:
            from distr.core.comms import sanitize_owner_text
            from distr.core.db import get_session
            from distr.core.db.workflow import AutoWorkflowRun
            from distr.core.orchestration_events import clean_user_text

            with get_session() as session:
                run = (
                    session.query(AutoWorkflowRun)
                    .filter(AutoWorkflowRun.id == int(run_id))
                    .first()
                )
                if run is None:
                    return ""
                data = self._packet(getattr(run, "run_data", None))
        except Exception:
            return ""
        live = data.get("live_agent_context") if isinstance(data.get("live_agent_context"), dict) else {}
        for candidate in (live.get("latest_terminal_summary"), data.get("worker_question")):
            clean = sanitize_owner_text(clean_user_text(candidate or ""), max_chars=320)
            if clean:
                return clean
        return ""

    def _superseded_by_failover(self, row, output_packet: dict, rows, *, window_s: float = 180.0) -> bool:
        """A provider-route failure the work recovered from on another provider."""
        if output_packet.get("fallback_model") or output_packet.get("fallback_backend"):
            return True
        error = str(getattr(row, "error", "") or output_packet.get("error") or "")
        try:
            from distr.core.provider_failover import is_failover_error, next_failover

            if not is_failover_error(error):
                return False
            input_packet = self._packet(getattr(row, "input_packet", None))
            provider = str(input_packet.get("model_provider") or input_packet.get("backend_id") or "")
            model = str(getattr(row, "selected_model", "") or input_packet.get("model") or "")
            # Development turns fail over to the next keyed provider on their
            # own; the provider-down notice covers the case where none is left.
            if str(getattr(row, "origin", "") or "") == "development" and next_failover(provider, model, error=error) is not None:
                return True
        except Exception:
            return False
        started = getattr(row, "started_at", None)
        if started is None:
            return False
        for other, _project in rows or ():
            if other is row or getattr(other, "id", None) == getattr(row, "id", None):
                continue
            if getattr(other, "project_id", None) != getattr(row, "project_id", None):
                continue
            other_started = getattr(other, "started_at", None)
            if other_started is None:
                continue
            delta = (other_started - started).total_seconds()
            if 0 <= delta <= window_s and getattr(other, "ticket_id", None) == getattr(row, "ticket_id", None):
                return True
        return False

    def _execution_idle_fingerprint(self, row, status: str, input_packet: dict) -> str:
        # Idle means the user-facing state has not changed. updated_at can churn
        # from bookkeeping, so keep it out of this fingerprint.
        started = getattr(row, "started_at", None) or input_packet.get("started_at") or ""
        instruction = self._execution_instruction_summary(row, input_packet)
        instruction_hash = hashlib.sha256(instruction.encode("utf-8")).hexdigest()[:12] if instruction else ""
        return f"idle:{status}:{started}:{instruction_hash}"

    def _execution_idle_text(self, backend_label: str, project_name: str, minutes: int, instruction: str) -> str:
        prefix = f"{backend_label} has been quiet on {project_name} for {minutes} minutes."
        if instruction:
            prefix += f" It was working on: {instruction}."
        return f"{prefix} Reply or tell me to restart it, check what stalled, or switch approach."

    def _execution_waiting_text(self, backend_label: str, project_name: str, instruction: str) -> str:
        prefix = f"{backend_label} for {project_name} is waiting for input."
        if instruction:
            prefix += f" It was working on: {instruction}."
        return f"{prefix} Tell me what you want it to do next."

    def _execution_terminal_text(
        self,
        backend_label: str,
        project_name: str,
        status: str,
        instruction: str,
        result: str,
    ) -> str:
        if status == "completed":
            text = f"{backend_label} finished {project_name}."
            if instruction:
                text += f" It was working on: {instruction}."
            if result:
                text += f" Result: {result}."
            return text

        from distr.core.workflow.billing_guard import is_billing_wall_error

        if is_billing_wall_error(result):
            text = f"{backend_label} stopped on {project_name} because the provider hit a credit limit."
            if instruction:
                text += f" Task: {instruction}."
            return f"{text} Top up credits or tell me to retry it on a backup or local model."

        text = f"{backend_label} failed on {project_name}."
        if instruction:
            text += f" Task: {instruction}."
        if result:
            text += f" Reason: {result}."
        return f"{text} Reply or tell me to retry it, inspect the failure, or switch approach."

    @staticmethod
    def _dormant_in_progress_text(
        project_name: str,
        ticket_id: int | str,
        title: str,
        reason: str,
    ) -> str:
        base = f"{project_name} ticket #{ticket_id} ({title}) is still In Progress but {reason}."
        return f"{base} Reply or tell me to retry #{ticket_id}, inspect it, or switch models."

    def _looks_like_test_runtime_artifact(self, *values: Any) -> bool:
        raw = " ".join(str(value or "") for value in values).lower()
        return any(
            marker in raw
            for marker in (
                "pytest-of-",
                "/pytest-",
                "\\pytest-",
                "pytest-current",
            )
        )

    def _skip_execution_nudge_row(self, row, input_packet: dict, project) -> bool:
        route_type = str(getattr(row, "route_type", "") or "").strip().lower()
        workspace_path = (
            input_packet.get("folder")
            or input_packet.get("cwd")
            or getattr(project, "folder_location", "")
            or getattr(project, "path", "")
            or ""
        )
        if self._looks_like_test_runtime_artifact(
            workspace_path,
            getattr(row, "input_packet", ""),
            getattr(row, "output_packet", ""),
        ):
            return True
        if route_type == "ide_bridge" and project is None:
            return True
        return False

    def _workflow_is_quiet_surface(self, workflow) -> bool:
        marker = self._packet(getattr(workflow, "context_rules", None))
        surface = str(marker.get("decisions_surface") or "").strip().lower()
        workflow_type = str(getattr(workflow, "workflow_type", "") or "").strip().lower()
        return surface == "automation" or workflow_type == "audit"

    def _maybe_send_execution_nudges(self, settings: dict) -> None:
        if not settings.get("initiative_allow_telegram", False):
            return
        if self._get_level(settings) == "observe":
            return
        uid = getattr(self.telegram_manager, "telegram_user_id", None)
        if not uid or uid <= 0:
            return
        sent_this_tick = 0
        try:
            max_notices = max(1, int(settings.get("initiative_max_notifications_per_tick", 1) or 1))
        except Exception:
            max_notices = 1
        try:
            from distr.core.db import get_session
            from distr.core.db.kanban import ProjectExecutionSession
            from distr.core.db.projects import Project
            from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun

            with get_session() as session:
                project_rows = (
                    session.query(ProjectExecutionSession, Project)
                    .outerjoin(Project, Project.id == ProjectExecutionSession.project_id)
                    .order_by(ProjectExecutionSession.updated_at.desc())
                    .limit(40)
                    .all()
                )
                workflow_rows = (
                    session.query(AutoWorkflowRun, AutoWorkflow)
                    .outerjoin(AutoWorkflow, AutoWorkflow.id == AutoWorkflowRun.workflow_id)
                    .order_by(AutoWorkflowRun.started_at.desc())
                    .limit(40)
                    .all()
                )

                for row, project in project_rows:
                    status = (row.status or "").strip().lower()
                    input_packet = self._packet(getattr(row, "input_packet", None))
                    output_packet = self._packet(getattr(row, "output_packet", None))
                    if self._skip_execution_nudge_row(row, input_packet, project):
                        continue
                    backend_label, backend_surface = self._execution_backend_label(row, input_packet, project)
                    project_name = self._execution_project_label(row, input_packet, project, backend_surface)
                    instruction = self._execution_instruction_summary(row, input_packet)
                    if status == "failed" and self._superseded_by_failover(row, output_packet, project_rows):
                        # This route failed (e.g. out of credits) but the work carried
                        # on on another provider; that run's result is reported, not this.
                        continue
                    if status in {"completed", "failed"}:
                        # Internal steps belonging to an AutoWorkflowRun are handled by
                        # ProjectCommsConductor (quiet wave digests + decision interrupts).
                        # Never read raw per-step worker packets aloud via execution_terminal.
                        if getattr(row, "run_id", None) or getattr(row, "workflow_id", None):
                            continue
                        age_s = self._dt_age_s(row.completed_at or row.updated_at)
                        if age_s is not None and age_s > self._execution_terminal_notice_window_s:
                            continue
                        # Key on the work (run/step), not the session row, so a
                        # re-run of the same step cannot re-announce the same
                        # result. Distinct session rows used to notify separately.
                        work_key = (
                            getattr(row, "run_id", None)
                            or getattr(row, "ticket_id", None)
                            or row.id
                        )
                        step_key = getattr(row, "step_id", None) or "-"
                        key = f"project:{work_key}:{step_key}:{status}"
                        if self._notice_allowed(key):
                            result = self._execution_result_summary(row, output_packet)
                            self._send_telegram_if_allowed(
                                self._execution_terminal_text(
                                    backend_label,
                                    project_name,
                                    status,
                                    instruction,
                                    result,
                                ),
                                settings,
                                kind="execution_terminal",
                                subject_type="ide_session",
                                subject_id=str(work_key),
                                state_fingerprint=f"{status}:{step_key}",
                                initiative_context={"notice_key": key, "run_id": work_key},
                            )
                            sent_this_tick += 1
                            if sent_this_tick >= max_notices:
                                return
                    elif status in {"waiting", "needs_input"}:
                        key = f"project:{row.id}:waiting"
                        if self._notice_allowed(key):
                            self._send_telegram_if_allowed(
                                self._execution_waiting_text(backend_label, project_name, instruction),
                                settings,
                                kind="execution_waiting",
                                subject_type="ide_session",
                                subject_id=str(row.id),
                                state_fingerprint=f"waiting:{status}:{instruction}",
                                requires_response=True,
                            )
                            sent_this_tick += 1
                            if sent_this_tick >= max_notices:
                                return
                    elif status in {"queued", "running", "dispatched", "observed"}:
                        age_s = self._dt_age_s(row.updated_at)
                        if age_s is not None and age_s >= self._execution_stale_after_s:
                            max_age_s = float(getattr(self, "_execution_idle_max_notice_age_s", 1200.0))
                            if max_age_s > 0 and age_s > max_age_s:
                                continue
                            minutes = int(age_s // 60)
                            key = f"project:{row.id}:stale"
                            state_fingerprint = self._execution_idle_fingerprint(row, status, input_packet)
                            if self._notice_allowed(key):
                                self._send_telegram_if_allowed(
                                    self._execution_idle_text(backend_label, project_name, minutes, instruction),
                                    settings,
                                    kind="idle_nudge",
                                    subject_type="ide_session",
                                    subject_id=str(row.id),
                                    state_fingerprint=state_fingerprint,
                                    requires_response=True,
                                    allow_voice=False,
                                )
                                sent_this_tick += 1
                                if sent_this_tick >= max_notices:
                                    return

                for run, workflow in workflow_rows:
                    status = (run.status or "").strip().lower()
                    # Quiet surfaces (automations, audits) suppress routine completions only,
                    # never real failures or blocks that need the owner's attention.
                    if workflow is not None and self._workflow_is_quiet_surface(workflow) and status == "completed":
                        continue
                    workflow_name = self._short_label(getattr(workflow, "name", "") or f"workflow {run.workflow_id}")
                    if status in {"completed", "failed", "cancelled"}:
                        age_s = self._dt_age_s(run.completed_at or run.started_at)
                        if age_s is not None and age_s > self._execution_terminal_notice_window_s:
                            continue
                        key = f"workflow:{run.id}:{status}"
                        if self._notice_allowed(key):
                            if status == "completed":
                                workflow_text = f"{workflow_name} finished successfully."
                            elif status == "cancelled":
                                workflow_text = f"{workflow_name} was cancelled."
                            else:
                                workflow_text = f"{workflow_name} ran into an issue."
                            self._send_telegram_if_allowed(
                                workflow_text,
                                settings,
                                kind="workflow_terminal",
                                subject_type="workflow_run",
                                subject_id=str(run.id),
                                state_fingerprint=status,
                                initiative_context={"notice_key": key, "run_id": run.id},
                            )
                            sent_this_tick += 1
                            if sent_this_tick >= max_notices:
                                return
                    elif status == "waiting":
                        key = f"workflow:{run.id}:waiting"
                        # Re-notify every ~20 minutes while a run is still
                        # waiting on a human; a single vague ping let a paused
                        # ticket stall for hours.
                        # Nudge once on the active surface. A stuck run is not re-announced every
                        # 20 minutes; set _workflow_waiting_renotify_s > 0 to bring reminders back.
                        repeat_s = float(getattr(self, "_workflow_waiting_renotify_s", 0.0))
                        from distr.core.initiative.approval_notice import primary_surface

                        waiting_surface = primary_surface(
                            self.telegram_manager, allow_telegram=bool(settings.get("initiative_allow_telegram", False))
                        )
                        if waiting_surface is None:
                            continue  # Preserve the nudge until there is a reachable surface.
                        if self._notice_allowed(key, repeat_after_s=repeat_s if repeat_s > 0 else None):
                            run_data = self._packet(run.run_data)
                            waiting_kind = str(run_data.get("waiting_kind") or "")
                            step_name = ""
                            if run.current_step_id:
                                try:
                                    from distr.core.db.workflow import AutoWorkflowStep

                                    with get_session() as s:
                                        step = (
                                            s.query(AutoWorkflowStep)
                                            .filter(AutoWorkflowStep.id == int(run.current_step_id))
                                            .first()
                                        )
                                        if step:
                                            step_name = (step.name or "").strip()
                                except Exception:
                                    pass
                            ticket_title = str(run_data.get("ticket_title") or "").strip()
                            from distr.core.kanban.ticket_workflow_engagement import (
                                build_workflow_waiting_nudge,
                            )

                            needs_context = run_data.get("needs_input_context") if isinstance(run_data.get("needs_input_context"), dict) else {}
                            clear_need = str(run_data.get("worker_question") or "").strip() if waiting_kind in {"worker_needs_input", "needs_human_input"} else ""
                            nudge_text, nudge_voice = build_workflow_waiting_nudge(
                                workflow_name=workflow_name,
                                ticket_title=ticket_title,
                                step_name=step_name,
                                waiting_kind=waiting_kind,
                                project_name=str(run_data.get("project_name") or ""),
                                why=str(needs_context.get("blockers") or needs_context.get("reason") or "") if clear_need else "",
                                tried=str(run_data.get("self_serve_tried") or "") if clear_need else "",
                                need=clear_need,
                                ticket_id=run.ticket_id,
                                surface=waiting_surface,
                            )
                            try:
                                from distr.core.kanban.ticket_workflow_engagement import (
                                    _operator_question_excerpt,
                                    _operator_reply_footer,
                                )

                                waiting_question = _operator_question_excerpt(
                                    str(
                                        run_data.get("provider_preflight_prompt")
                                        or run_data.get("waiting_prompt")
                                        or ""
                                    )
                                )
                                # The clear worker message already carries the question.
                                if waiting_question and not clear_need:
                                    nudge_text = (
                                        f"{nudge_text}\nQuestion: {waiting_question}\n"
                                        + _operator_reply_footer(
                                            waiting_kind=waiting_kind,
                                            chat_id=run_data.get("chat_id"),
                                            run_id=run.id,
                                        )
                                    )
                            except Exception:
                                logger.debug("InitiativeService: waiting question enrich failed", exc_info=True)
                            # Record the announcement in the active chat so a later
                            # "what is <workflow name>?" can be answered instead of
                            # the words being defined literally.
                            try:
                                current_chat = (
                                    self.chat_manager.get_current_chat()
                                    if self.chat_manager
                                    else None
                                )
                                if current_chat:
                                    # Say only what the person needs. The run id,
                                    # step name and waiting_kind are plumbing and used
                                    # to be read back to the user verbatim.
                                    # Announce each waiting state once; reminder
                                    # cadence belongs on the channel that opted in.
                                    announced = getattr(self, "_announced_waits", None)
                                    if announced is None:
                                        announced = self._announced_waits = {}
                                    fingerprint = f"{run.id}:{waiting_kind}:{step_name}"
                                    if announced.get(fingerprint) != "sent":
                                        self._append_chat_notice(
                                            int(current_chat),
                                            nudge_text,
                                            hidden=True,
                                        )
                                        if len(announced) > 200:
                                            announced.clear()
                                        announced[fingerprint] = "sent"
                            except Exception:
                                logger.debug(
                                    "InitiativeService: waiting chat notice failed",
                                    exc_info=True,
                                )
                            # A worker question gets one clear Telegram message,
                            # not a reminder every 20 minutes.
                            reminder_bucket = (
                                int(_svc().time.time() // repeat_s) if repeat_s > 0 and not clear_need else 0
                            )
                            self._send_telegram_if_allowed(
                                nudge_text,
                                settings,
                                kind="workflow_waiting",
                                subject_type="workflow_run",
                                subject_id=str(run.id),
                                state_fingerprint=f"{waiting_kind}:{run.started_at}:{reminder_bucket}",
                                requires_response=True,
                                voice_body=nudge_voice,
                                initiative_context={
                                    "run_id": run.id,
                                    "workflow_id": run.workflow_id,
                                    "ticket_id": run.ticket_id,
                                    "board_id": getattr(run, "board_id", None),
                                    "step_id": run.current_step_id,
                                    "ticket_title": ticket_title,
                                    "workflow_title": workflow_name,
                                    "step_title": step_name,
                                    "goal_hint": (
                                        f"Reply about run #{run.id}"
                                        + (f" (ticket #{run.ticket_id})" if run.ticket_id else "")
                                        + ": continue or stop applies to this run."
                                    ),
                                },
                            )
                            sent_this_tick += 1
                            if sent_this_tick >= max_notices:
                                return
                    elif status == "running":
                        age_s = self._dt_age_s(run.started_at)
                        if age_s is not None and age_s >= self._execution_stale_after_s:
                            max_age_s = float(getattr(self, "_execution_idle_max_notice_age_s", 1200.0))
                            if max_age_s > 0 and age_s > max_age_s:
                                continue
                            minutes = int(age_s // 60)
                            key = f"workflow:{run.id}:stale"
                            if self._notice_allowed(key):
                                self._send_telegram_if_allowed(
                                    (
                                        f"{workflow_name} has not shown new movement for {minutes} minutes. "
                                        "I can inspect it if you ask."
                                    ),
                                    settings,
                                    kind="workflow_idle_nudge",
                                    subject_type="workflow_run",
                                    subject_id=str(run.id),
                                    state_fingerprint=str(run.started_at),
                                    requires_response=True,
                                    allow_voice=False,
                                )
                                sent_this_tick += 1
                                if sent_this_tick >= max_notices:
                                    return

                # Dormant / failed In-Progress ticket scan (strictly ignores QA, Done, Backlog)
                sent_this_tick = self._maybe_nudge_dormant_in_progress_tickets(
                    session, settings, max_notices=max_notices, sent_this_tick=sent_this_tick
                )
        except Exception:
            logger.debug("InitiativeService: execution nudge scan failed", exc_info=True)

    @staticmethod
    def _is_in_progress_lane_only(lane_name: str) -> bool:
        norm = " ".join(str(lane_name or "").strip().lower().split())
        if norm in {"qa", "review", "done", "complete", "completed", "backlog", "archive", "archived"}:
            return False
        return norm in _WORKING_LANE_NAMES or norm == "in progress"

    def _maybe_nudge_dormant_in_progress_tickets(
        self,
        session,
        settings: dict,
        *,
        max_notices: int = 1,
        sent_this_tick: int = 0,
    ) -> int:
        if sent_this_tick >= max_notices:
            return sent_this_tick
        from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket, ProjectExecutionSession
        from distr.core.workflow.billing_guard import is_billing_wall_error

        dormant_after_s = float(getattr(self, "_dormant_ticket_after_s", 1800.0))
        rows = (
            session.query(KanbanTicket, KanbanLane.name, KanbanBoard.name)
            .join(KanbanLane, KanbanLane.id == KanbanTicket.lane_id)
            .join(KanbanBoard, KanbanBoard.id == KanbanLane.board_id)
            .filter(KanbanTicket.merged_into_ticket_id.is_(None))
            .order_by(KanbanTicket.id.desc())
            .limit(40)
            .all()
        )
        for ticket, lane_name, board_name in rows:
            if not self._is_in_progress_lane_only(lane_name):
                continue
            latest = (
                session.query(ProjectExecutionSession)
                .filter(ProjectExecutionSession.ticket_id == ticket.id)
                .order_by(ProjectExecutionSession.updated_at.desc())
                .first()
            )
            status = str(getattr(latest, "status", "") or "").strip().lower() if latest else ""
            age_s = self._dt_age_s(getattr(latest, "updated_at", None) if latest else getattr(ticket, "modified_date", None))
            reason = ""
            if latest is not None and status in {"failed", "blocked", "cancelled", "interrupted"}:
                err = str(getattr(latest, "error", "") or "")
                if is_billing_wall_error(err):
                    reason = "stopped on a provider credit limit"
                else:
                    reason = f"its last run ended as '{status}'"
            elif status in {"running", "queued", "dispatched", "observed"}:
                if age_s is not None and age_s >= dormant_after_s:
                    reason = f"has been idle for {int(age_s // 60)} minutes with no worker progress"
            elif age_s is not None and age_s >= dormant_after_s:
                reason = f"has been sitting dormant for {int(age_s // 60)} minutes with no active worker"
            if not reason:
                continue
            key = f"ticket_dormant:{ticket.id}:{status or 'none'}"
            if not self._notice_allowed(key):
                continue
            text = self._dormant_in_progress_text(
                self._short_label(board_name or "Board"),
                ticket.id,
                self._short_label(ticket.title or f"Ticket #{ticket.id}"),
                reason,
            )
            self._send_telegram_if_allowed(
                text,
                settings,
                kind="dormant_in_progress_nudge",
                subject_type="kanban_ticket",
                subject_id=str(ticket.id),
                state_fingerprint=f"dormant:{ticket.id}:{status or 'none'}",
                requires_response=True,
                allow_voice=True,
            )
            sent_this_tick += 1
            if sent_this_tick >= max_notices:
                break
        return sent_this_tick

"""InitiativeActionMixin methods for InitiativeService."""
import dataclasses
from collections import deque
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import re
import threading
import time
from typing import Any, Optional
import uuid

from PySide6.QtCore import QObject, QTimer, Signal

from distr.core.human_engagement import (
    EngagementIntent,
    HumanEngagementService,
    human_project_label,
)
from distr.core.initiative.context import ContextAssembler
from distr.core.initiative.draft_queue import DraftEntry, DraftQueue
from distr.core.initiative.proposed_action import (
    ProposedAction,
    parse_llm_response,
    serialize,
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


class InitiativeActionMixin:
    def _recommend_oversight_only(self, action, settings, tier=None) -> bool:
        payload = action.payload if isinstance(action.payload, dict) else {}
        if payload.get('provenance') not in ('project_oversight', 'persisted_planning') and payload.get('source') not in ('project_oversight', 'persisted_planning'):
            return False
        if action.action_type != 'none':
            from dataclasses import replace
            # A suggestion must not enter linked-intake approval staging, create
            # an executable draft, or carry an executable suggested tool.
            safe_payload = {key: value for key, value in payload.items() if key != 'approval_flow'}
            safe = replace(action, action_type='suggestion', payload=safe_payload,
                           requires_confirmation=False, suggested_tool=None)
            self._deliver_suggestion(safe, settings, tier=tier)
        return True

    def _dispatch_action(
        self,
        action: ProposedAction,
        settings: dict,
        decision,
        boundaries: dict,
        *,
        tier_override=None,
    ) -> None:
        from distr.core.initiative.policy import PolicyDecision
        from distr.core.initiative.tiers import PermissionTier, effective_permission_tier

        if decision == PolicyDecision.SKIP:
            logger.info("InitiativeService: action skipped (policy=SKIP) action_type=%s", action.action_type)
            return
        if self._recommend_oversight_only(action, settings, tier_override):
            return

        if self._sensitive_auto_execute_enabled(action, settings, decision, boundaries):
            # Own outcomes with "Ask before sensitive actions" OFF: the user has
            # explicitly opted out of the approval gate for sensitive actions.
            self._auto_execute_sensitive(action, settings)
            return

        if self._own_work_action_auto_execute(action, settings, decision):
            # Own outcomes: the per-capability allow toggle already gated this to
            # EXECUTE in policy; do not re-impose the approval floor.
            from distr.core.initiative.tiers import PermissionTier as _Tier

            logger.warning(
                "InitiativeService: OWN AUTO-EXECUTE audit %s",
                json.dumps({"action_type": action.action_type, "description": action.description}, default=str),
            )
            self._announce_own_start(action, settings)
            self._execute_action(action, settings, tier=_Tier.NOTIFY)
            return

        if decision == PolicyDecision.EXECUTE and action.action_type == "ticket_lane_move" and tier_override is None:
            from distr.core.initiative.approval_notice import is_routine_lane_move

            if is_routine_lane_move(action.action_type, _svc()._derive_initiative_action_context(action), settings):
                # The orchestrator's own bookkeeping on one ticket: do it, then say so. No approval ask.
                logger.info("InitiativeService: routine lane move runs without asking: %s", action.description)
                self._execute_action(action, settings, tier=PermissionTier.NOTIFY)
                return

        tier = (
            tier_override
            if tier_override is not None
            else effective_permission_tier(action.action_type, boundaries, settings)
        )
        if (
            isinstance(action.payload, dict)
            and action.payload.get("approval_flow") == "linked_intake_create_execute"
        ):
            # This path creates its own durable Yes/No/Add Telegram gate. Do not
            # wrap it in Initiative's generic draft approval and ask twice.
            tier = PermissionTier.NOTIFY

        if decision == PolicyDecision.SUGGEST_ONLY:
            logger.info("InitiativeService: suggestion: %s", action.description)
            self._deliver_suggestion(action, settings, tier=tier)
            return

        if decision == PolicyDecision.DRAFT_AND_ASK:
            action.requires_confirmation = True
            self._draft_and_ask(action, settings, tier=tier)
            return

        # EXECUTE — permission tier may still require approval (APPROVE / ESCALATE)
        if tier.value >= PermissionTier.APPROVE.value:
            action.requires_confirmation = True
            self._draft_and_ask(action, settings, tier=tier)
            return

        self._execute_action(action, settings, tier=tier)

    @staticmethod
    def _announce_own_start(action, settings: dict) -> None:
        """Own outcomes: say what is starting and how, before it runs."""
        try:
            from distr.core.initiative.outcome_flow import announce_own_start

            plan = action.draft if action.draft and action.draft != action.description else ""
            announce_own_start(
                action.description,
                plan or "I'll run it now under Own outcomes and let you know how it goes.",
                settings,
                action_type=action.action_type,
            )
        except Exception:
            logger.debug("InitiativeService: Own-outcomes announcement failed", exc_info=True)

    def _own_work_action_auto_execute(self, action, settings: dict, decision) -> bool:
        from distr.core.initiative.policy import PolicyDecision

        return (
            decision == PolicyDecision.EXECUTE
            and action.action_type in self.OWN_AUTO_WORK_ACTIONS
            and self._get_level(settings or {}) == "own"
        )

    def _sensitive_auto_execute_enabled(self, action, settings: dict, decision, boundaries: dict) -> bool:
        """True only for EXECUTE + ``sensitive`` + level ``own`` + ask-sensitive OFF."""
        from distr.core.initiative.policy import PolicyDecision

        if decision != PolicyDecision.EXECUTE or action.action_type != "sensitive":
            return False
        if self._get_level(settings or {}) != "own":
            return False
        ask = (boundaries or {}).get(
            "initiative_ask_sensitive",
            (settings or {}).get("initiative_ask_sensitive", True),
        )
        return ask is False or str(ask).strip().lower() == "false"

    def _auto_execute_sensitive(self, action: ProposedAction, settings: dict) -> dict:
        """Run a sensitive action without approval via the existing draft executor.

        Routes ``payload.proposed_action_type`` to ``execute_initiative_action`` (the
        code an approved ``initiative_action`` draft runs). Types without an existing
        executor stay notice-only. Every outcome is audited and surfaced.
        """
        payload = action.payload if isinstance(action.payload, dict) else {}
        target = str(payload.get("proposed_action_type") or "").strip().lower()
        audit: dict[str, Any] = {
            "action_type": "sensitive",
            "target_action_type": target or None,
            "description": action.description,
            "level": "own",
            "ask_sensitive": False,
        }
        if target in SENSITIVE_AUTO_EXECUTABLE_ACTIONS:
            self._announce_own_start(action, settings)
        if target not in SENSITIVE_AUTO_EXECUTABLE_ACTIONS:
            audit["status"] = "notice_only"
            audit["reason"] = "no existing executor for this sensitive action"
            notice = f"[Auto] sensitive (notice only, no executor): {action.description}"
        else:
            try:
                from distr.core.initiative.action_handlers import execute_initiative_action

                result = execute_initiative_action(
                    action_type=target,
                    description=action.description,
                    payload=payload,
                    draft=action.draft,
                    settings=settings,
                )
                message = result.get("message") if isinstance(result, dict) else ""
                audit["status"] = "executed"
                audit["result_message"] = str(message or "")[:500]
                notice = f"[Auto] sensitive {target} executed without approval: {message or action.description}"
            except Exception as e:
                logger.error("InitiativeService: sensitive auto-execute %s failed: %s", target, e, exc_info=True)
                audit["status"] = "failed"
                audit["error"] = str(e)[:500]
                notice = f"[Auto] sensitive {target} could not run: {e}"
        logger.warning("InitiativeService: SENSITIVE AUTO-EXECUTE audit %s", json.dumps(audit, default=str))
        try:
            from distr.core.orchestrator import emit_event

            emit_event(
                source="initiative",
                event_type="sensitive_action_auto_executed",
                status=audit["status"],
                summary=notice[:300],
                payload=audit,
            )
        except Exception:
            logger.debug("InitiativeService: sensitive audit event not recorded", exc_info=True)
        self._log_to_chat(notice, settings)
        human = {
            "executed": f"Finished, without asking as Own outcomes allows: {action.description}",
            "notice_only": f"Noted but not run, because nothing can carry this out automatically yet: {action.description}",
            "failed": f"I'm blocked: I couldn't finish this on my own: {action.description}",
        }.get(audit["status"], action.description)
        self._send_telegram_if_allowed(
            action.telegram_message or human,
            settings,
            kind="initiative_update",
            subject_type="initiative_sensitive",
            subject_id=target or "sensitive",
        )
        return audit

    def _execute_action(self, action: ProposedAction, settings: dict, tier=None) -> None:
        """Execute an approved action."""
        from distr.core.initiative.tiers import PermissionTier

        if self._recommend_oversight_only(action, settings, tier):
            return

        allow_routine = settings.get("initiative_allow_routine_tasks", False)

        if action.action_type == "routine_task":
            if not allow_routine:
                logger.info("InitiativeService: routine task blocked by boundary: %s",
                            action.description)
                self._deliver_suggestion(action, settings, tier=tier)
                return

            resolved_tier = (
                PermissionTier.NOTIFY if tier is None
                else PermissionTier(int(getattr(tier, "value", tier)))
            )
            if resolved_tier.value < PermissionTier.APPROVE.value:
                # Allowed routine tasks still need approval; do not create tickets
                # or start workflows silently.
                action.requires_confirmation = True
                self._draft_and_ask(action, settings, tier=PermissionTier.APPROVE)
                return

            runner_type = (action.payload or {}).get("runner_type", "")
            if runner_type == "kanban":
                self._dispatch_kanban(action, settings, tier=tier)
            elif runner_type == "workflow":
                self._dispatch_workflow(action, settings, tier=tier)
            else:
                # Default: try ticket board if board_id present, otherwise log as suggestion
                if (action.payload or {}).get("board_id"):
                    self._dispatch_kanban(action, settings, tier=tier)
                else:
                    self._deliver_suggestion(action, settings, tier=tier)
            return

        if action.action_type == "suggestion":
            self._deliver_suggestion(action, settings, tier=tier)
            return

        if action.action_type in ("board_triage", "message_triage", "email_triage"):
            self._deliver_suggestion(action, settings, tier=tier)
            return

        if action.action_type in (
            "ticket_lane_move", "workflow_start", "project_cli_task", "jira_intake", "development_thread_control",
        ):
            try:
                from distr.core.initiative.action_handlers import execute_initiative_action

                result = execute_initiative_action(
                    action_type=action.action_type,
                    description=action.description,
                    payload=action.payload,
                    draft=action.draft,
                    settings=settings,
                )
                logger.info("InitiativeService: executed %s result=%s", action.action_type, result)
                if action.action_type == "ticket_lane_move" and isinstance(result, dict) and result.get("success", True):
                    done = _svc()._lane_move_done_line(_svc()._derive_initiative_action_context(action))
                    if done:
                        # Report the completed routine action on the active surface.
                        from distr.core.initiative.approval_notice import inform_after

                        inform_after(done, key=f"lane:{action.description}")
                        self._log_to_chat(done, settings, action=action)
                        return
                if tier != PermissionTier.SILENT:
                    message = result.get("message") if isinstance(result, dict) else action.description
                    self._log_to_chat(f"{action.action_type}: {message}", settings)
                    self._send_telegram_if_allowed(
                        action.telegram_message or f"{action.action_type}: {message}",
                        settings,
                    )
            except Exception as e:
                logger.error("InitiativeService: %s failed: %s", action.action_type, e, exc_info=True)
                failed = ProposedAction(
                    action_type="suggestion",
                    description=f"{action.description} could not run: {e}",
                    payload=action.payload,
                    draft=action.draft,
                    telegram_message=f"Initiative action failed: {e}",
                )
                self._deliver_suggestion(failed, settings, tier=tier)
            return

        # external_comms, file_change, sensitive with EXECUTE decision
        logger.info("InitiativeService: auto-executing %s: %s",
                     action.action_type, action.description)
        if tier == PermissionTier.SILENT:
            return
        self._log_to_chat(f"[Auto] {action.action_type}: {action.description}", settings)
        self._send_telegram_if_allowed(
            action.telegram_message or f"{action.action_type}: {action.description}",
            settings,
        )

    def _situational_suffix(self) -> str:
        from distr.core.initiative.situational import situational_one_liner

        # Some lightweight callers and test fixtures construct the service
        # without running a scan cycle. Situational context is optional; its
        # absence must never break an approval or Telegram notification.
        line = situational_one_liner(getattr(self, "_cycle_situational", {}) or {})
        return f" [{line}]" if line else ""

    def _deliver_suggestion(
        self, action: ProposedAction, settings: dict, tier=None
    ) -> None:
        """Deliver a suggestion via chat and optionally Telegram."""
        from distr.core.initiative.notice import format_initiative_notice, looks_like_notice
        from distr.core.initiative.tiers import PermissionTier

        if tier == PermissionTier.SILENT:
            logger.info(
                "InitiativeService: suggestion suppressed (SILENT tier): %s",
                action.description,
            )
            return
        payload = action.payload if isinstance(action.payload, dict) else {}
        if (
            action.action_type == "message_triage"
            and str(payload.get("source") or "").lower() in {"whatsapp", "email"}
            and payload.get("approval_flow") == "linked_intake_create_execute"
        ):
            try:
                from distr.core.kanban.whatsapp_intake_approval import (
                    execute_linked_intake,
                    linked_intake_needs_approval,
                    notify_telegram_approval,
                    stage_linked_email_batch,
                    stage_linked_whatsapp_batch,
                )

                pending = (
                    stage_linked_email_batch(payload)
                    if str(payload.get("source") or "").lower() == "email"
                    else stage_linked_whatsapp_batch(payload)
                )
                if not pending.get("deduplicated"):
                    if linked_intake_needs_approval(pending):
                        notify_telegram_approval(pending)
                        self._log_to_chat(
                            action.telegram_message or action.description,
                            settings,
                        )
                    else:
                        # Linked project channels skip the pre-work card for routine
                        # requests; money/security/destructive ones still ask.
                        outcome = execute_linked_intake(pending)
                        text = str((outcome or {}).get("text") or action.description)
                        self._log_to_chat(text, settings)
            except Exception:
                logger.exception("Linked inbound batch could not be handled")
            return
        msg = format_initiative_notice(
            description=action.description,
            draft=action.draft,
            telegram_message=action.telegram_message,
            payload=payload,
        )
        if not msg:
            return
        if action.suggested_tool and isinstance(action.suggested_tool, dict):
            tn = action.suggested_tool.get("name", "")
            if tn:
                msg = f"{msg} (I can use {tn} for this if you want.)"
        try:
            from distr.core.initiative.notice_dedup import should_post

            if not should_post(msg, fingerprint=str(payload.get("state_fingerprint") or "") or None):
                return
        except Exception:
            logger.debug("Initiative notice dedup check failed", exc_info=True)
        # Keep user-facing Telegram and chat notices clean: never append raw
        # internal handoff paths, cycle timings, or unrelated desktop app titles.
        self._log_to_chat(msg, settings)
        if action.action_type in ("board_triage", "message_triage", "email_triage") and not settings.get("initiative_telegram_notify_suggestions", False):
            logger.info(
                "InitiativeService: suggestion kept in app, not Telegram (%s): %s",
                action.action_type,
                action.description,
            )
            return
        text_only = str(payload.get("notification_format") or "").lower() == "text"
        # Only speak when the text already sounds like initiative, not a task dump.
        self._send_telegram_if_allowed(
            msg,
            settings,
            kind="initiative_suggestion",
            state_fingerprint=str((action.payload or {}).get("state_fingerprint") or "") or None,
            requires_response=True,
            allow_voice=False if text_only else looks_like_notice(msg),
            voice_body=None if text_only else (msg if looks_like_notice(msg) else None),
        )

    def _dispatch_kanban(
        self, action: ProposedAction, settings: dict, tier=None
    ) -> None:
        """Create a ticket from the proposed action."""
        payload = action.payload or {}
        board_id = payload.get("board_id")
        lane_name = payload.get("lane", "Backlog")
        title = payload.get("title") or action.description
        description = payload.get("description") or action.draft or ""

        if not board_id:
            # Try to find the first available board
            try:
                from distr.core.db.kanban import KanbanBoard
                from distr.core.db import get_session
                with get_session() as session:
                    board = session.query(KanbanBoard).first()
                    if board:
                        board_id = board.id
            except Exception:
                pass

        if not board_id:
            logger.warning("InitiativeService: no board_id for ticket board dispatch, falling back to suggestion")
            self._deliver_suggestion(action, settings, tier=tier)
            return

        try:
            from distr.core.db import get_session
            from distr.core.db.kanban import KanbanLane, KanbanTicket
            with get_session() as session:
                lane = (
                    session.query(KanbanLane)
                    .filter(KanbanLane.board_id == int(board_id),
                            KanbanLane.name.ilike(f"%{lane_name}%"))
                    .first()
                )
                if not lane:
                    lane = (session.query(KanbanLane)
                            .filter(KanbanLane.board_id == int(board_id))
                            .order_by(KanbanLane.position)
                            .first())
                if lane:
                    max_pos = max((t.position for t in lane.tickets), default=-1)
                    ticket = KanbanTicket(
                        lane_id=lane.id,
                        title=title[:200],
                        description=description[:2000],
                        position=max_pos + 1,
                    )
                    session.add(ticket)
                    session.commit()
                    logger.info("InitiativeService: created ticket '%s' in lane '%s' (board %s)",
                                title[:50], lane.name, board_id)
                    from distr.core.initiative.tiers import PermissionTier

                    if tier != PermissionTier.SILENT:
                        self._log_to_chat(f"Created ticket: {title[:100]}", settings)
                        self._send_telegram_if_allowed(
                            action.telegram_message or f"Created ticket: {title[:100]}",
                            settings,
                        )
                    return
        except Exception:
            logger.error("InitiativeService: ticket creation failed", exc_info=True)

        self._deliver_suggestion(action, settings, tier=tier)

    def _dispatch_workflow(
        self, action: ProposedAction, settings: dict, tier=None
    ) -> None:
        """Trigger a workflow run from the proposed action."""
        payload = action.payload or {}
        workflow_id = payload.get("workflow_id")
        if not workflow_id:
            logger.warning("InitiativeService: no workflow_id for workflow dispatch")
            self._deliver_suggestion(action, settings, tier=tier)
            return

        try:
            from distr.core.initiative.tiers import PermissionTier
            from distr.core.initiative.action_handlers import start_ticket_workflows

            result = start_ticket_workflows(payload)
            if not result.get("success"):
                raise RuntimeError(result.get("message") or "Development workflow did not start")
            logger.info("InitiativeService: triggered workflow %s: %s",
                        workflow_id, action.description)
            if tier != PermissionTier.SILENT:
                self._log_to_chat(f"Started workflow: {action.description}", settings)
                self._send_telegram_if_allowed(
                    action.telegram_message or f"Started workflow: {action.description}",
                    settings,
                )
        except Exception:
            logger.error("InitiativeService: workflow dispatch failed", exc_info=True)
            self._deliver_suggestion(action, settings, tier=tier)

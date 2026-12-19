"""Initiative Service - proactive agent behaviour based on initiative level (package facade)."""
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

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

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
_ACTIVE_INITIATIVE_SERVICE = None


def get_initiative_service():
    """Return the active InitiativeService singleton, if initialized."""
    return _ACTIVE_INITIATIVE_SERVICE


from .actions import InitiativeActionMixin
from .cycles import InitiativeCycleMixin
from .execution_nudges import InitiativeNudgeMixin
from .notifications import InitiativeNotificationMixin


class InitiativeService(
    InitiativeCycleMixin,
    InitiativeActionMixin,
    InitiativeNotificationMixin,
    InitiativeNudgeMixin,
):
    """Proactive agent initiative loop, policy gate, approvals, and execution nudges."""

    IDLE_TIMEOUT_MS = 300_000   # 5 minutes
    SCHEDULE_TICK_MS = 60_000   # 1 minute
    MIN_CYCLE_SPACING_S = 45.0
    OWN_AUTO_WORK_ACTIONS = frozenset({
        "ticket_lane_move",
        "workflow_start",
        "project_cli_task",
        "development_thread_control",
    })
    _REMOTE_CONTEXT_KEYS = (
        "thread_id", "requires_response", "engagement_kind", "engagement_subject_type",
        "engagement_subject_id", "engagement_priority", "engagement_goal_hint",
        "workflow_id", "run_id", "step_id", "ticket_id", "board_id", "project_id",
        "execution_session_id", "ticket_title", "workflow_title", "step_title", "state_fingerprint",
    )

    def __init__(self, telegram_manager, chat_manager, event_queue=None):
        global _ACTIVE_INITIATIVE_SERVICE
        _ACTIVE_INITIATIVE_SERVICE = self
        self.telegram_manager = telegram_manager
        self.chat_manager = chat_manager
        self.event_queue = event_queue
        self._draft_queue = _svc().DraftQueue()
        self._context_assembler = _svc().ContextAssembler()
        self._idle_timer = _svc().QTimer()
        self._idle_timer.setSingleShot(True)
        self._idle_timer.timeout.connect(self._on_idle_timer_expired)
        self._schedule_timer = _svc().QTimer()
        self._schedule_timer.timeout.connect(self._on_schedule_tick)
        self._qt_bridge = _InitiativeQtBridge()
        self._qt_bridge.reset_idle_timer_requested.connect(self._reset_idle_timer_on_qt)
        self._cycle_lock = threading.Lock()
        self._cycle_running = False
        self._schedule_tick_running = False
        self._schedule_tick_lock = threading.Lock()
        self._stopped = False
        self._started = False
        self._last_cycle_error: Optional[str] = None
        self._last_cycle_at: Optional[float] = None  # Unix timestamp
        self._cycle_count: int = 0
        self._consecutive_cycle_failures: int = 0
        self._last_cycle_success_at: Optional[float] = None
        self._last_cycle_failure_at: Optional[float] = None
        self._last_chat_stream_finished_at: Optional[float] = None
        self._cycle_situational: dict = {}
        # Proposal dedup: track (action_type, payload_hash, timestamp) so the
        # same action is not repeatedly proposed within cooldown_seconds.
        self._recent_proposals: deque = deque()
        self._proposal_cooldown_s: float = 7_200.0  # 2 hours; approvals should not nag.
        self._last_handoff_resume_fingerprint: Optional[str] = None  # suppress repeat handoff resumes
        self._execution_notice_cache: dict[str, float] = {}
        self._execution_stale_after_s: float = 900.0
        self._execution_stale_repeat_s: float = 1800.0
        self._execution_idle_max_notice_age_s: float = 1200.0
        self._execution_terminal_notice_window_s: float = 3600.0
        # Run settings migration on init
        try:
            from distr.core.utils import load_settings_from_db
            from distr.core.initiative.policy import migrate_initiative_level
            settings = load_settings_from_db()
            level = settings.get("initiative_level", "operate")
            migrated = migrate_initiative_level(level)
            # Persisted: legacy values (incl. removed ``assist``) become their
            # current posture once, on the first start after upgrade.
            if migrated != level and migrated in ("observe", "operate", "own"):
                from distr.core.utils import save_settings_to_db

                save_settings_to_db({"initiative_level": migrated})
                logger.info("InitiativeService: migrated initiative_level %r -> %r", level, migrated)
        except Exception:
            logger.error("InitiativeService: failed to run settings migration on init", exc_info=True)

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._stopped = False
        from distr.core.signals import signal_manager
        signal_manager.chat_stream_finished.connect(self._reset_idle_timer)
        signal_manager.chat_stream_started.connect(self._on_chat_started)
        self._idle_timer.start(self.IDLE_TIMEOUT_MS)
        self._schedule_timer.start(self.SCHEDULE_TICK_MS)
        threading.Thread(target=self._run_setup_check, name="decisions-setup-check", daemon=True).start()
        logger.debug("InitiativeService: started")

    def _run_setup_check(self) -> None:
        """Self-check setup once at start; speak only if nothing can work."""
        try:
            from distr.core.setup_check import automation_model_routes, linked_projects, run_setup_check
            from distr.core.utils import load_settings_from_db

            settings = load_settings_from_db() or {}
            report = run_setup_check(
                settings,
                projects=linked_projects(),
                probe_cloud=True,
                automation_routes=automation_model_routes(),
            )
            for issue in report.issues:
                logger.info("Setup check: %s %s (%s)", issue.message, issue.action,
                            "routed around" if issue.routed_around else "needs attention")
            message = report.one_message()
            if message:
                self._send_telegram_if_allowed(
                    message,
                    settings,
                    kind="setup_check",
                    subject_type="setup",
                    subject_id="setup",
                    state_fingerprint=hashlib.sha256(message.encode("utf-8")).hexdigest()[:16],
                    requires_response=True,
                    priority="high",
                )
        except Exception:
            logger.debug("InitiativeService: setup check failed", exc_info=True)

    def stop(self) -> None:
        if not self._started:
            return
        self._stopped = True
        self._started = False
        from distr.core.signals import signal_manager
        try:
            signal_manager.chat_stream_finished.disconnect(self._reset_idle_timer)
        except Exception:
            pass
        try:
            signal_manager.chat_stream_started.disconnect(self._on_chat_started)
        except Exception:
            pass
        self._idle_timer.stop()
        self._schedule_timer.stop()
        logger.debug("InitiativeService: stopped")

    def get_pending_drafts(self) -> list:
        """Return all pending draft entries (for the web UI)."""
        self._draft_queue.expire_old()
        self._drop_settled_drafts()
        return [dataclasses.asdict(e) for e in self._draft_queue.get_all()]

    def _drop_settled_drafts(self) -> int:
        """Forget lane moves that already happened by another route."""
        def lane_of(ticket_id: int):
            from distr.core.db import get_session
            from distr.core.db.kanban import KanbanLane, KanbanTicket

            with get_session() as db:
                ticket = db.get(KanbanTicket, int(ticket_id))
                lane = db.get(KanbanLane, ticket.lane_id) if ticket is not None else None
                return lane.name if lane is not None else None

        try:
            return self._draft_queue.drop_settled_lane_moves(lane_of)
        except Exception:
            logger.debug("Initiative: settled-draft sweep failed", exc_info=True)
            return 0

    def approve_draft(self, draft_id: str) -> bool:
        """Run optional ``execute_payload``, then remove the draft entry."""
        from distr.core.initiative.draft_execute import approve_draft_in_queue

        removed = approve_draft_in_queue(self._draft_queue, draft_id)
        if removed:
            logger.info("InitiativeService: draft %s approved and removed", draft_id)
        return removed

    def reject_draft(self, draft_id: str) -> bool:
        """Reject and remove a draft entry."""
        removed = self._draft_queue.reject(draft_id)
        if removed:
            logger.info("InitiativeService: draft %s rejected and removed", draft_id)
        return removed

    def get_status(self) -> dict:
        """Return observable cycle status for the settings UI."""
        now = _svc().time.time()
        if self._consecutive_cycle_failures >= 3:
            status = "failing"
        elif self._consecutive_cycle_failures > 0:
            status = "degraded"
        elif self._cycle_running:
            status = "running"
        else:
            status = "healthy"
        return {
            "status": status,
            "running": self._cycle_running if hasattr(self, '_cycle_running') else False,
            "cycle_count": self._cycle_count,
            "last_cycle_at": self._last_cycle_at,
            "last_cycle_ago_s": round(now - self._last_cycle_at, 1) if self._last_cycle_at else None,
            "last_error": self._last_cycle_error,
            "consecutive_failures": self._consecutive_cycle_failures,
            "last_success_at": self._last_cycle_success_at,
            "last_failure_at": self._last_cycle_failure_at,
            "last_success_ago_s": round(now - self._last_cycle_success_at, 1) if self._last_cycle_success_at else None,
            "last_failure_ago_s": round(now - self._last_cycle_failure_at, 1) if self._last_cycle_failure_at else None,
        }

    def _record_cycle_success(self) -> None:
        """Reset failure streak after a completed cycle."""
        previous_failures = self._consecutive_cycle_failures
        self._consecutive_cycle_failures = 0
        self._last_cycle_success_at = _svc().time.time()
        if previous_failures > 0:
            logger.info(
                "InitiativeService: recovered after %s consecutive cycle failure(s)",
                previous_failures,
            )

    def _record_cycle_failure(self) -> None:
        """Increment streak and log loudly after repeated failures."""
        self._consecutive_cycle_failures += 1
        self._last_cycle_failure_at = _svc().time.time()
        if self._consecutive_cycle_failures >= 3:
            logger.error(
                "InitiativeService: %s consecutive cycle failures — last_error=%s",
                self._consecutive_cycle_failures,
                (self._last_cycle_error or "").split("\n")[0][:500],
            )

"""H1: Autonomous orchestrator intervention on worker_stalled or failed steps.

Controlled by DECISIONS_AUTO_STALL_RECOVERY=1.
Escalation ladder per step (for real stalls and crashes):
  1st stall/failure -> stop stuck worker, retry once with a steer explaining the stall/activity.
  2nd stall/failure -> stop stuck worker, re-slice remaining work and retry once.
  3rd+ stall/failure (or run/loop cap hit) -> escalate to human decision (waiting).

Incident classification (VNX workflow_supervisor pattern):
  - human_gate -> skip_human_gate (never auto-approve start/route/human gates)
  - missing_handoff_field -> handoff_repair_h5 (do not burn H1 retry ladder)
  - provider_credits_exhausted (OpenRouter 402) -> pause_queue_h9 (pause queue, do not burn H1 retries)
  - worker_stall / worker_crash / step_failure -> h1_ladder

Invariants:
- Never auto-approves start approvals, route approvals, or human checkpoints.
- Idempotent across heartbeat ticks and process restarts via handled_keys tracking.
- Audits every intervention in run_data['autonomous_stall_recovery']['audit']
  and as a ProjectExecutionEvent ('orchestrator_intervention').
- Reaps recorded worker process groups with PID/PGID reuse guard before retrying.
- Dispatches retries only after DB commit so no SQLite write lock is held.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

AUTO_STALL_RECOVERY_ENV = "DECISIONS_AUTO_STALL_RECOVERY"
MAX_STEP_INTERVENTIONS = 2
MAX_RUN_INTERVENTIONS = 4
MAX_STEP_LOOP_CAP = 3

_HUMAN_GATE_KEYS = (
    "pending_route_approval",
    "route_approval_pending",
    "provider_preflight_pending",
    "pending_start_approval",
    "start_approval_pending",
)
_HUMAN_WAITING_KINDS = frozenset(
    {
        "route_approval",
        "start_approval",
        "human_checkpoint",
        "worker_needs_input",
        "approval",
    }
)

_CREDIT_402_RE = re.compile(
    r"(?:\bhttp\s*402\b|\bstatus\s*402\b|\bopenrouter\b[^\n]{0,40}\b402\b|"
    r"\bpayment\s+required\b|\binsufficient\s+credits?\b|\bout\s+of\s+credits?\b|"
    r"\bcredit\s+limit\s+(?:reached|exceeded)\b)",
    re.IGNORECASE,
)

_HANDOFF_FIELD_RE = re.compile(
    r"(?:missing\s+(?:required\s+)?(?:handoff\s+)?(?:field|expected\s+output)s?|"
    r"\b(?:dependency_status|completion_manifest|completion_gaps|check_results|end_to_end_journeys)\b"
    r"[^\n]{0,60}\b(?:missing|required|absent|empty)\b|"
    r"\b(?:missing|required)\b[^\n]{0,60}"
    r"\b(?:dependency_status|completion_manifest|completion_gaps|check_results|end_to_end_journeys)\b)",
    re.IGNORECASE,
)

_NON_RECOVERABLE_FAILURE_RE = re.compile(
    r"(?:infinite\s+loop\s+prevented|read-only\s+validation|cancelled\s+by\s+user|approval_scope_changed)",
    re.IGNORECASE,
)


AUTO_STALL_RECOVERY_SOAK_ENV = "DECISIONS_AUTO_STALL_RECOVERY_SOAK"
AUTO_STALL_RECOVERY_FORCE_ENV = "DECISIONS_AUTO_STALL_RECOVERY_FORCE"
SOAK_MIN_OBSERVATIONS = 5


def _env_flag(name: str) -> bool:
    raw = str(os.environ.get(name, "") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def soak_ledger_path() -> Path:
    override = str(os.environ.get("DECISIONS_H1_SOAK_PATH") or "").strip()
    if override:
        return Path(override)
    return Path.home() / ".decisions" / "h1_stall_soak.json"


def record_stall_soak_observation(*, run_id: int, unsafe: bool = False) -> dict[str, Any]:
    """Record one stall observation for the H1 soak. Never retries work."""
    path = soak_ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    observations = int(data.get("observations") or 0) + 1
    unsafe_count = int(data.get("unsafe") or 0) + (1 if unsafe else 0)
    payload = {
        "observations": observations,
        "unsafe": unsafe_count,
        "last_run_id": int(run_id),
        "complete": observations >= SOAK_MIN_OBSERVATIONS and unsafe_count == 0,
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def soak_complete() -> bool:
    """True when the soak ledger has enough safe observations."""
    path = soak_ledger_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except Exception:
        return False
    return bool(isinstance(data, dict) and data.get("complete"))


def auto_stall_recovery_enabled() -> bool:
    """Return True when autonomous stall recovery may retry work.

    Default stays off. ``DECISIONS_AUTO_STALL_RECOVERY=1`` records soak
    observations and still refuses autonomous retries until the soak is
    complete, unless ``DECISIONS_AUTO_STALL_RECOVERY_FORCE=1`` is set.
    """
    if _env_flag(AUTO_STALL_RECOVERY_FORCE_ENV):
        return True
    if not _env_flag(AUTO_STALL_RECOVERY_ENV):
        return False
    return soak_complete()


def _has_human_gate(data: dict[str, Any]) -> bool:
    waiting_kind = str(data.get("waiting_kind") or "").strip().lower()
    if waiting_kind in _HUMAN_WAITING_KINDS:
        return True
    if str(data.get("human_intervention_state") or "").strip().lower() == "needs_human_input":
        return True
    return any(bool(data.get(key)) for key in _HUMAN_GATE_KEYS)


def classify_incident(
    error_text: str = "",
    *,
    health_report: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
    decision_warning: str = "",
) -> dict[str, str]:
    """Classify a stall or failure before choosing a recovery action.

    Routes:
      - skip_human_gate: pending approval or human checkpoint
      - pause_queue_h9: OpenRouter 402 / depleted credits
      - handoff_repair_h5: missing required handoff field
      - non_recoverable: explicit loop-prevented / read-only / user cancel
      - h1_ladder: real worker stall or crash eligible for stop -> retry -> reslice -> escalate
    """
    if isinstance(data, dict) and _has_human_gate(data):
        return {
            "incident_class": "human_gate",
            "route": "skip_human_gate",
            "reason": "Run is waiting on a human approval or input gate.",
        }

    combined = "\n".join(part for part in (str(error_text or ""), str(decision_warning or "")) if part).strip()

    if combined and _CREDIT_402_RE.search(combined):
        return {
            "incident_class": "provider_credits_exhausted",
            "route": "pause_queue_h9",
            "reason": "Provider returned HTTP 402 / insufficient credits; pausing queue under H9.",
        }

    if combined and _HANDOFF_FIELD_RE.search(combined):
        return {
            "incident_class": "missing_handoff_field",
            "route": "handoff_repair_h5",
            "reason": "Missing required handoff field; routing to H5 repair instead of H1 retry ladder.",
        }

    if combined and _NON_RECOVERABLE_FAILURE_RE.search(combined):
        return {
            "incident_class": "non_recoverable_policy",
            "route": "non_recoverable",
            "reason": "Terminal policy/loop failure; not eligible for autonomous retry.",
        }

    if health_report and (health_report.get("stalled") or (health_report.get("worker_health") or {}).get("state") == "stalled"):
        return {
            "incident_class": "worker_stall",
            "route": "h1_ladder",
            "reason": "Worker heartbeat/output stalled.",
        }

    return {
        "incident_class": "worker_crash",
        "route": "h1_ladder",
        "reason": "Worker process crashed or step failed unexpectedly.",
    }


def stop_stuck_worker(
    run_id: int,
    project_id: int | None,
    backend_id: str,
    session_ids: list[int],
    *,
    board_id: int | None = None,
) -> bool:
    """Best-effort terminate a stuck one-shot worker process and its process group."""
    stopped = False
    try:
        from distr.core.project_cli_backends.registry.process_registry import (
            abort_backend_process,
            reap_worker_process_groups,
        )
    except Exception:
        return False

    # 1. Reap recorded worker process groups (PID/PGID reuse-safe) so no child
    #    process can keep writing to the worktree after retry starts.
    try:
        if reap_worker_process_groups(int(run_id), session_ids=list(session_ids)):
            stopped = True
    except Exception:
        logger.debug("reap_worker_process_groups failed for run=%s", run_id, exc_info=True)

    if not project_id:
        return stopped

    # 2. Also abort any matching in-memory one-shot process entry (workflow run_id + session fallback).
    async def _abort() -> bool:
        aborted = False
        attempts: list[tuple[int | None, str | None]] = [(int(run_id), "workflow")]
        for sid in session_ids:
            attempts.append((int(sid), None))
            attempts.append((int(sid), "session"))
        for exec_id, exec_kind in attempts:
            try:
                res = await abort_backend_process(
                    int(project_id),
                    str(backend_id or "pi"),
                    board_id=board_id,
                    execution_id=exec_id,
                    execution_kind=exec_kind,
                )
                aborted = aborted or bool(res)
            except Exception:
                logger.debug(
                    "abort_backend_process skipped for run=%s exec_id=%s kind=%s",
                    run_id,
                    exec_id,
                    exec_kind,
                    exc_info=True,
                )
        return aborted

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None and loop.is_running():
        try:
            fut = asyncio.run_coroutine_threadsafe(_abort(), loop)
            return bool(stopped or fut.result(timeout=5.0))
        except Exception:
            return stopped
    try:
        return bool(stopped or asyncio.run(_abort()))
    except Exception:
        return stopped


def _record_intervention_event(
    *,
    session_id: int | None,
    action: str,
    message: str,
    audit_entry: dict[str, Any],
) -> None:
    if not session_id:
        return
    try:
        from distr.core.kanban.project_execution import append_execution_event

        append_execution_event(
            int(session_id),
            "orchestrator_intervention",
            message=message,
            payload=audit_entry,
        )
    except Exception:
        logger.debug("append_execution_event failed for intervention", exc_info=True)


def _apply_h1_ladder(
    *,
    run: Any,
    data: dict[str, Any],
    step_id: int | None,
    incident_key: str,
    incident_class: str,
    basis: str,
    stall_type: str | None,
    age_seconds: int | None,
    last_activity: str | None,
    error_summary: str | None,
    health: dict[str, Any] | None,
    project_id: int | None,
    backend_id: str,
    session_ids: list[int],
    stale_sessions: list[Any],
    now_dt: Any,
) -> dict[str, Any]:
    step_key = str(step_id or "unknown")
    latest_session_id = max(session_ids) if session_ids else 0

    state = data.get("autonomous_stall_recovery")
    if not isinstance(state, dict):
        state = {}
    handled_keys = list(state.get("handled_keys") or [])
    if incident_key in handled_keys:
        return {"action": "already_handled", "dispatch": None, "notify_prompt": None}

    attempts_by_step = dict(state.get("attempts_by_step") or {})
    step_attempts = int(attempts_by_step.get(step_key, 0) or 0)
    total_attempts = int(state.get("total_attempts", 0) or 0)
    step_loops = int((data.get("step_loop_counts") or {}).get(step_key, 0) or 0)
    max_step = int(state.get("max_step_interventions") or MAX_STEP_INTERVENTIONS)
    max_run = int(state.get("max_run_interventions") or MAX_RUN_INTERVENTIONS)

    # Step 1: Always stop the stuck worker and terminalize stale sessions.
    worker_stopped = stop_stuck_worker(
        int(run.id),
        project_id,
        backend_id,
        session_ids,
        board_id=getattr(run, "board_id", None),
    )
    for sess in stale_sessions:
        sess.status = "failed"
        sess.completed_at = now_dt
        sess.error_message = f"Worker {incident_class} ({basis}); stopped by autonomous orchestrator."

    handled_keys.append(incident_key)
    state["handled_keys"] = handled_keys[-50:]

    cap_hit = (
        step_attempts >= max_step
        or total_attempts >= max_run
        or step_loops >= MAX_STEP_LOOP_CAP
        or step_id is None
    )

    detail_parts: list[str] = []
    if stall_type:
        detail_parts.append(f"stall_type={stall_type}")
    elif basis:
        detail_parts.append(basis)
    if age_seconds is not None:
        detail_parts.append(f"{age_seconds}s without progress")
    if last_activity:
        detail_parts.append(f"last activity: {last_activity}")
    if error_summary:
        detail_parts.append(f"error: {error_summary[:180]}")
    detail_str = "; ".join(detail_parts) or basis

    if cap_hit:
        action = "escalate"
        reason = (
            f"Loop/intervention cap reached (step_attempts={step_attempts}/{max_step}, "
            f"total_attempts={total_attempts}/{max_run}, step_loops={step_loops}/{MAX_STEP_LOOP_CAP})."
        )
        prompt = (
            f"Autonomous recovery exhausted after {step_attempts} attempt(s) on step {step_key} "
            f"({incident_class}: {detail_str}). Stuck worker stopped. "
            f"Human decision needed: inspect the worktree, change approach, or stop the run."
        )
        if health is not None:
            data["worker_health"] = health
        data["waiting_kind"] = "worker_stalled" if incident_class == "worker_stall" else "step_failed"
        data["waiting_prompt"] = prompt
        data["human_intervention_state"] = "needs_human_input"
        run.status = "waiting"
        dispatch_target = None
        notify_prompt = prompt
    else:
        next_attempt = step_attempts + 1
        attempts_by_step[step_key] = next_attempt
        state["attempts_by_step"] = attempts_by_step
        state["total_attempts"] = total_attempts + 1

        if next_attempt == 1:
            action = "retry_with_steer"
            reason = f"First {incident_class} ({detail_str}); stopped stuck worker and retrying once with steer."
            steer_msg = (
                f"Autonomous recovery (attempt 1/{max_step}): previous worker "
                f"{'stalled' if incident_class == 'worker_stall' else 'failed'} "
                f"({detail_str}) on step {step_key}. "
                f"The stuck worker was stopped. Resume from the existing worktree state, "
                f"avoid repeating the blocked command, and complete the step cleanly."
            )
        else:
            action = "reslice"
            reason = f"Second {incident_class} ({detail_str}); stopped stuck worker and re-slicing remaining work."
            steer_msg = (
                f"Autonomous recovery (attempt {next_attempt}/{max_step} - re-slice): step {step_key} "
                f"{'stalled' if incident_class == 'worker_stall' else 'failed'} again ({detail_str}). "
                f"Split the remaining work into a smaller, independently verifiable sub-slice, "
                f"finish and verify that bounded piece cleanly, and record any deferred remainder in completion_gaps."
            )
            data["autonomous_reslice_active"] = True

        steer_entry = {
            "message": steer_msg,
            "ts": time.time(),
            "backend_id": backend_id,
            "delivered": False,
            "method": "autonomous_stall_recovery",
            "source": "orchestrator_h1",
            "human_intervention_state": "autonomous_recovery",
        }
        steers = data.get("pending_harness_steers")
        if not isinstance(steers, list):
            steers = []
        steers.append(steer_entry)
        data["pending_harness_steers"] = steers[-20:]
        data["last_harness_steer"] = steer_entry
        if health is not None:
            data["worker_health"] = {**health, "state": "recovering"}
        data.pop("waiting_kind", None)
        data.pop("waiting_prompt", None)
        data["next_action"] = "worker_continue"
        run.status = "running"
        dispatch_target = (int(step_id), int(run.id))
        notify_prompt = None

    audit_entry = {
        "ts": time.time(),
        "stall_key": incident_key,
        "incident_class": incident_class,
        "step_id": step_id,
        "session_id": latest_session_id,
        "backend_id": backend_id,
        "basis": basis,
        "stall_type": stall_type,
        "last_activity": last_activity,
        "age_seconds": age_seconds,
        "attempt": int(attempts_by_step.get(step_key, step_attempts)),
        "action": action,
        "worker_stopped": bool(worker_stopped),
        "dispatched": dispatch_target is not None,
        "reason": reason,
    }
    audit_log = list(state.get("audit") or [])
    audit_log.append(audit_entry)
    state["audit"] = audit_log[-50:]
    data["autonomous_stall_recovery"] = state
    run.run_data = json.dumps(data)

    logger.info(
        "H1 autonomous recovery: run=%s step=%s class=%s action=%s key=%s",
        run.id,
        step_id,
        incident_class,
        action,
        incident_key,
    )
    return {
        "action": action,
        "incident_class": incident_class,
        "dispatch": dispatch_target,
        "notify_prompt": notify_prompt,
        "session_id": latest_session_id or None,
        "audit_entry": audit_entry,
    }


def handle_stalled_run(
    db: Any,
    run: Any,
    data: dict[str, Any],
    *,
    health_report: dict[str, Any],
    stale_sessions: list[Any],
    now_dt: Any,
) -> dict[str, Any]:
    """Evaluate and apply autonomous H1 stall recovery inside an active DB session."""
    classification = classify_incident(health_report=health_report, data=data)
    if classification["route"] == "skip_human_gate":
        return {"action": "skipped_human_gate", "dispatch": None, "notify_prompt": None}

    health = health_report.get("worker_health") or {}
    basis = str(health.get("basis") or "heartbeat")
    stall_type = health.get("stall_type")
    last_activity = health.get("last_activity")
    age_seconds = health.get("heartbeat_age_seconds")
    step_id = run.current_step_id
    step_key = str(step_id or "unknown")
    session_ids = [int(s.id) for s in stale_sessions if getattr(s, "id", None) is not None]
    latest_session_id = max(session_ids) if session_ids else 0
    stall_key = f"{step_key}:{latest_session_id}:{basis}"

    route = data.get("execution_route") if isinstance(data.get("execution_route"), dict) else {}
    backend_id = str(health.get("backend_id") or route.get("backend") or "pi")
    project_id = None
    for s in stale_sessions:
        if getattr(s, "project_id", None):
            project_id = int(s.project_id)
            break

    return _apply_h1_ladder(
        run=run,
        data=data,
        step_id=step_id,
        incident_key=stall_key,
        incident_class=classification["incident_class"],
        basis=basis,
        stall_type=stall_type,
        age_seconds=age_seconds,
        last_activity=last_activity,
        error_summary=None,
        health=health,
        project_id=project_id,
        backend_id=backend_id,
        session_ids=session_ids,
        stale_sessions=stale_sessions,
        now_dt=now_dt,
    )


def handle_failed_step(
    db: Any,
    run: Any,
    data: dict[str, Any],
    *,
    step_id: int | None,
    error_text: str,
    now_dt: Any,
    decision_warning: str = "",
    failure_token: str | None = None,
) -> dict[str, Any]:
    """Evaluate a failed step through incident classification and the H1 ladder.

    - Missing handoff fields -> returns action='handoff_repair_h5' without burning H1 retries.
    - OpenRouter 402 / depleted credits -> pauses run with waiting_kind='provider_credits_exhausted'
      and returns action='pause_queue_h9' without burning H1 retries.
    - Real worker crashes / step failures -> applies H1 retry -> reslice -> escalate ladder.
    """
    classification = classify_incident(
        error_text=error_text,
        data=data,
        decision_warning=decision_warning,
    )
    route_choice = classification["route"]
    incident_class = classification["incident_class"]

    if route_choice == "skip_human_gate":
        return {"action": "skipped_human_gate", "incident_class": incident_class, "dispatch": None, "notify_prompt": None}

    if route_choice == "non_recoverable":
        return {"action": "non_recoverable", "incident_class": incident_class, "dispatch": None, "notify_prompt": None}

    state = data.get("autonomous_stall_recovery")
    if not isinstance(state, dict):
        state = {}

    if route_choice == "pause_queue_h9":
        prompt = (
            f"Provider credits exhausted (HTTP 402) on step {step_id}. "
            f"Queue paused under H9 without burning H1 retries. Top up provider credits before resuming."
        )
        data["waiting_kind"] = "provider_credits_exhausted"
        data["waiting_prompt"] = prompt
        data["human_intervention_state"] = "needs_human_input"
        data["queue_paused_reason"] = "openrouter_402"
        run.status = "waiting"
        audit_entry = {
            "ts": time.time(),
            "incident_class": incident_class,
            "step_id": step_id,
            "action": "pause_queue_h9",
            "dispatched": False,
            "reason": classification["reason"],
        }
        audit_log = list(state.get("audit") or [])
        audit_log.append(audit_entry)
        state["audit"] = audit_log[-50:]
        data["autonomous_stall_recovery"] = state
        run.run_data = json.dumps(data)
        return {
            "action": "pause_queue_h9",
            "incident_class": incident_class,
            "dispatch": None,
            "notify_prompt": prompt,
            "audit_entry": audit_entry,
        }

    if route_choice == "handoff_repair_h5":
        audit_entry = {
            "ts": time.time(),
            "incident_class": incident_class,
            "step_id": step_id,
            "action": "handoff_repair_h5",
            "dispatched": False,
            "reason": classification["reason"],
        }
        audit_log = list(state.get("audit") or [])
        audit_log.append(audit_entry)
        state["audit"] = audit_log[-50:]
        data["autonomous_stall_recovery"] = state
        run.run_data = json.dumps(data)
        return {
            "action": "handoff_repair_h5",
            "incident_class": incident_class,
            "dispatch": None,
            "notify_prompt": None,
            "audit_entry": audit_entry,
        }

    # Real crash / step failure -> H1 stop + retry -> reslice -> escalate ladder.
    from distr.core.db.kanban import ProjectExecutionSession

    stale_sessions = (
        db.query(ProjectExecutionSession)
        .filter(
            ProjectExecutionSession.run_id == int(run.id),
            ProjectExecutionSession.completed_at.is_(None),
            ProjectExecutionSession.status.in_(("initializing", "queued", "running", "waiting", "paused")),
        )
        .all()
    )
    session_ids = [int(s.id) for s in stale_sessions if getattr(s, "id", None) is not None]
    project_id = None
    for s in stale_sessions:
        if getattr(s, "project_id", None):
            project_id = int(s.project_id)
            break
    route_meta = data.get("execution_route") if isinstance(data.get("execution_route"), dict) else {}
    backend_id = str(route_meta.get("backend") or "pi")

    if failure_token:
        tok = str(failure_token)
    else:
        digest = hashlib.sha1(f"{step_id}:{error_text[:200]}:{max(session_ids) if session_ids else 0}".encode("utf-8")).hexdigest()[:12]
        tok = f"fail:{step_id}:{digest}"

    return _apply_h1_ladder(
        run=run,
        data=data,
        step_id=step_id,
        incident_key=tok,
        incident_class=incident_class,
        basis="step_failed",
        stall_type=None,
        age_seconds=None,
        last_activity=None,
        error_summary=str(error_text or "").strip()[:240] or "Step failed",
        health=None,
        project_id=project_id,
        backend_id=backend_id,
        session_ids=session_ids,
        stale_sessions=stale_sessions,
        now_dt=now_dt,
    )


def dispatch_recovered_step(step_id: int, run_id: int) -> Any:
    """Re-dispatch a recovered workflow step after DB commit."""
    from distr.core.workflow.dispatcher import StepDispatcher

    dispatcher = StepDispatcher()
    return dispatcher.run_in_workflow(int(step_id), int(run_id))


def maybe_recover_failed_step_on_end_run(
    *,
    run_id: int,
    step_id: int,
    error_text: str,
    decision_warning: str = "",
    clear_routed_step: Any = None,
) -> bool:
    """Run H1 failed-step recovery before terminalizing a failed run. Returns True if handled."""
    if not auto_stall_recovery_enabled():
        return False
    from distr.core.db import get_session
    from distr.core.db.time import utc_now_naive as _now
    from distr.core.db.workflow import AutoWorkflowRun
    from distr.gui.web.workflow_events import increment_workflow_updated

    recovery_outcome = None
    with get_session() as db:
        run_row = db.get(AutoWorkflowRun, int(run_id))
        if run_row is not None and run_row.status in {"running", "waiting"}:
            try:
                run_data = json.loads(run_row.run_data or "{}")
            except (TypeError, ValueError):
                run_data = {}
            if isinstance(run_data, dict):
                recovery_outcome = handle_failed_step(
                    db,
                    run_row,
                    run_data,
                    step_id=int(step_id),
                    error_text=error_text,
                    now_dt=_now(),
                    decision_warning=decision_warning,
                )
                db.commit()
    if not recovery_outcome or recovery_outcome.get("action") not in {
        "retry_with_steer",
        "reslice",
        "escalate",
        "pause_queue_h9",
    }:
        return False
    increment_workflow_updated()
    dispatch_target = recovery_outcome.get("dispatch")
    if dispatch_target:
        if callable(clear_routed_step):
            clear_routed_step(int(dispatch_target[0]))
        dispatch_recovered_step(dispatch_target[0], dispatch_target[1])
    return True

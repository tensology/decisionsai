"""H1: Autonomous orchestrator intervention on worker_stalled or failed steps.

Controlled by DECISIONS_AUTO_STALL_RECOVERY=1.
Escalation ladder per step:
  1st stall -> stop stuck worker, retry once with a steer explaining the stall.
  2nd stall -> stop stuck worker, re-slice remaining work and retry once.
  3rd+ stall (or run/loop cap hit) -> escalate to human decision (waiting).

Invariants:
- Never auto-approves start approvals, route approvals, or human checkpoints.
- Idempotent across heartbeat ticks and process restarts via stall_key tracking.
- Audits every intervention in run_data['autonomous_stall_recovery']['audit']
  and as a ProjectExecutionEvent ('orchestrator_intervention').
- Dispatches retries only after DB commit so no SQLite write lock is held.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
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


def auto_stall_recovery_enabled() -> bool:
    """Return True when autonomous orchestrator stall recovery is enabled via env."""
    raw = str(os.environ.get(AUTO_STALL_RECOVERY_ENV, "") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _has_human_gate(data: dict[str, Any]) -> bool:
    waiting_kind = str(data.get("waiting_kind") or "").strip().lower()
    if waiting_kind in _HUMAN_WAITING_KINDS:
        return True
    if str(data.get("human_intervention_state") or "").strip().lower() == "needs_human_input":
        return True
    return any(bool(data.get(key)) for key in _HUMAN_GATE_KEYS)


def stop_stuck_worker(
    run_id: int,
    project_id: int | None,
    backend_id: str,
    session_ids: list[int],
) -> bool:
    """Best-effort terminate a stuck one-shot worker process for this run."""
    if not project_id:
        return False
    try:
        from distr.core.project_cli_backends.registry.process_registry import abort_backend_process
    except Exception:
        return False

    async def _abort() -> bool:
        stopped = False
        targets = list(session_ids) or [None]
        for sid in targets:
            try:
                res = await abort_backend_process(
                    int(project_id),
                    str(backend_id or "pi"),
                    execution_id=int(sid) if sid is not None else int(run_id),
                )
                stopped = stopped or bool(res)
            except Exception:
                logger.debug("abort_backend_process skipped for run=%s sid=%s", run_id, sid, exc_info=True)
        return stopped

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None and loop.is_running():
        try:
            fut = asyncio.run_coroutine_threadsafe(_abort(), loop)
            return bool(fut.result(timeout=5.0))
        except Exception:
            return False
    try:
        return bool(asyncio.run(_abort()))
    except Exception:
        return False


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


def handle_stalled_run(
    db: Any,
    run: Any,
    data: dict[str, Any],
    *,
    health_report: dict[str, Any],
    stale_sessions: list[Any],
    now_dt: Any,
) -> dict[str, Any]:
    """Evaluate and apply autonomous H1 stall recovery inside an active DB session.

    Returns a dict with:
      - action: 'retry_with_steer' | 'reslice' | 'escalate' | 'already_handled' | 'skipped_human_gate'
      - dispatch: (step_id, run_id) tuple to dispatch AFTER commit, or None
      - notify_prompt: escalation prompt string when action == 'escalate', else None
      - session_id: latest stalled session id (for audit event)
      - audit_entry: dict recorded in run_data
    """
    if _has_human_gate(data):
        return {"action": "skipped_human_gate", "dispatch": None, "notify_prompt": None}

    health = health_report.get("worker_health") or {}
    basis = str(health.get("basis") or "heartbeat")
    age_seconds = health.get("heartbeat_age_seconds")
    step_id = run.current_step_id
    step_key = str(step_id or "unknown")
    session_ids = [int(s.id) for s in stale_sessions if getattr(s, "id", None) is not None]
    latest_session_id = max(session_ids) if session_ids else 0
    stall_key = f"{step_key}:{latest_session_id}:{basis}"

    state = data.get("autonomous_stall_recovery")
    if not isinstance(state, dict):
        state = {}
    handled_keys = list(state.get("handled_keys") or [])
    if stall_key in handled_keys:
        return {"action": "already_handled", "dispatch": None, "notify_prompt": None}

    attempts_by_step = dict(state.get("attempts_by_step") or {})
    step_attempts = int(attempts_by_step.get(step_key, 0) or 0)
    total_attempts = int(state.get("total_attempts", 0) or 0)
    step_loops = int((data.get("step_loop_counts") or {}).get(step_key, 0) or 0)
    max_step = int(state.get("max_step_interventions") or MAX_STEP_INTERVENTIONS)
    max_run = int(state.get("max_run_interventions") or MAX_RUN_INTERVENTIONS)

    route = data.get("execution_route") if isinstance(data.get("execution_route"), dict) else {}
    backend_id = str(route.get("backend") or "pi")
    project_id = None
    for s in stale_sessions:
        if getattr(s, "project_id", None):
            project_id = int(s.project_id)
            break

    # Step 1: Always stop the stuck worker and terminalize stale sessions.
    worker_stopped = stop_stuck_worker(int(run.id), project_id, backend_id, session_ids)
    for sess in stale_sessions:
        sess.status = "failed"
        sess.completed_at = now_dt
        sess.error_message = f"Worker stalled ({basis}); stopped by autonomous orchestrator."

    handled_keys.append(stall_key)
    state["handled_keys"] = handled_keys[-50:]

    cap_hit = (
        step_attempts >= max_step
        or total_attempts >= max_run
        or step_loops >= MAX_STEP_LOOP_CAP
        or step_id is None
    )

    if cap_hit:
        action = "escalate"
        reason = (
            f"Loop/intervention cap reached (step_attempts={step_attempts}/{max_step}, "
            f"total_attempts={total_attempts}/{max_run}, step_loops={step_loops}/{MAX_STEP_LOOP_CAP})."
        )
        prompt = (
            f"Autonomous recovery exhausted after {step_attempts} attempt(s) on step {step_key} "
            f"(latest stall: {basis}, {age_seconds}s). Stuck worker stopped. "
            f"Human decision needed: inspect the worktree, change approach, or stop the run."
        )
        data["worker_health"] = health
        data["waiting_kind"] = "worker_stalled"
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
            reason = f"First stall ({basis}, {age_seconds}s); stopped stuck worker and retrying once with stall steer."
            steer_msg = (
                f"Autonomous recovery (attempt 1/{max_step}): previous worker stalled "
                f"({basis}, {age_seconds}s without progress) on step {step_key}. "
                f"The stuck worker was stopped. Resume from the existing worktree state, "
                f"avoid repeating the blocked command, and complete the step cleanly."
            )
        else:
            action = "reslice"
            reason = f"Second stall ({basis}, {age_seconds}s); stopped stuck worker and re-slicing remaining work."
            steer_msg = (
                f"Autonomous recovery (attempt {next_attempt}/{max_step} - re-slice): step {step_key} "
                f"stalled again ({basis}, {age_seconds}s). Split the remaining work into a smaller, "
                f"independently verifiable sub-slice, finish and verify that bounded piece cleanly, "
                f"and record any deferred remainder in completion_gaps."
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
        data["worker_health"] = {**health, "state": "recovering"}
        data.pop("waiting_kind", None)
        data.pop("waiting_prompt", None)
        data["next_action"] = "worker_continue"
        run.status = "running"
        dispatch_target = (int(step_id), int(run.id))
        notify_prompt = None

    audit_entry = {
        "ts": time.time(),
        "stall_key": stall_key,
        "step_id": step_id,
        "session_id": latest_session_id,
        "basis": basis,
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
        "H1 autonomous stall recovery: run=%s step=%s action=%s stall_key=%s",
        run.id,
        step_id,
        action,
        stall_key,
    )
    return {
        "action": action,
        "dispatch": dispatch_target,
        "notify_prompt": notify_prompt,
        "session_id": latest_session_id or None,
        "audit_entry": audit_entry,
    }


def dispatch_recovered_step(step_id: int, run_id: int) -> Any:
    """Re-dispatch a recovered workflow step after DB commit."""
    from distr.core.workflow.dispatcher import StepDispatcher

    dispatcher = StepDispatcher()
    return dispatcher.run_in_workflow(int(step_id), int(run_id))

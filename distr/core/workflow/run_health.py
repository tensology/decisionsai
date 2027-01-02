"""Read-only run health projection. A stalled worker is never retried implicitly."""
from __future__ import annotations

import json
import logging
import os

from distr.core.db.kanban import ProjectExecutionEvent, ProjectExecutionSession
from distr.core.db.time import utc_now_naive
from distr.core.workflow.run_prompts import run_label

HEARTBEAT_CHECK_SECONDS = 30
# One missed check interval: a worker that sends heartbeats (about every 10s)
# is stalled once none arrived during a whole check interval.
HEARTBEAT_TIMEOUT_SECONDS = HEARTBEAT_CHECK_SECONDS
# Backends that never send heartbeats are judged on their last activity
# instead, with a longer window so quiet long-running steps are not flagged.
ACTIVITY_TIMEOUT_SECONDS = 600
# Events that keep arriving while a worker is blocked inside one tool call.
_NON_OUTPUT_EVENT_TYPES = ("heartbeat", "progress_warning")
IDLE_OUTPUT_TIMEOUT_SECONDS = 300
REPEATED_TOOL_CALL_THRESHOLD = 5
_TOOL_CALL_EVENT_TYPES = ("tool_call", "tool_use", "command", "bash", "exec")
_VOLATILE_PAYLOAD_KEYS = frozenset({"ts", "timestamp", "id", "call_id", "duration_ms", "elapsed_ms"})


def detect_repeated_tool_call_loop(events, *, threshold: int = REPEATED_TOOL_CALL_THRESHOLD):
    """Cheap deterministic check for N consecutive identical tool calls (Gemini CLI pattern).

    No model calls. Compares tool name + arguments so cross-file or varied calls never match.
    """
    if not events or len(events) < threshold:
        return None
    recent = list(events)[:threshold]
    sigs = []
    first_msg = ""
    for ev in recent:
        ev_type = str(getattr(ev, "event_type", "") or "").strip().lower()
        msg = " ".join(str(getattr(ev, "message", "") or "").strip().split())
        if not first_msg and msg:
            first_msg = msg
        payload_sig = ""
        raw_payload = getattr(ev, "payload", None)
        if raw_payload:
            try:
                parsed = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
                if isinstance(parsed, dict):
                    cleaned = {
                        k: v for k, v in parsed.items()
                        if str(k).lower() not in _VOLATILE_PAYLOAD_KEYS
                    }
                    payload_sig = json.dumps(cleaned, sort_keys=True, separators=(",", ":"))
            except (ValueError, TypeError):
                payload_sig = str(raw_payload).strip()
        sig = f"{ev_type}|{msg}|{payload_sig}"
        if sig == f"{ev_type}||":
            return None
        sigs.append(sig)
    if len(set(sigs)) == 1:
        return {
            "repeated_count": len(sigs),
            "signature": sigs[0][:240],
            "last_call": (first_msg or sigs[0])[:200],
        }
    return None


def idle_output_timeout_seconds() -> int:
    """Seconds without new worker output before a running session is worker_stalled.

    Configurable with DECISIONS_WORKER_IDLE_STALL_SECONDS (default 300).
    """
    import os

    try:
        value = int(os.environ.get("DECISIONS_WORKER_IDLE_STALL_SECONDS", "") or IDLE_OUTPUT_TIMEOUT_SECONDS)
    except ValueError:
        return IDLE_OUTPUT_TIMEOUT_SECONDS
    return value if value > 0 else IDLE_OUTPUT_TIMEOUT_SECONDS


_HUMAN_WAIT_KEYS = ("pending_route_approval", "route_approval_pending", "provider_preflight_pending")


def run_health(db, run, data, *, now=None, execution=None):
    now = now or utc_now_naive()
    if execution is None and run.id is not None:
        execution = db.query(ProjectExecutionSession).filter(
            ProjectExecutionSession.run_id == run.id,
            ProjectExecutionSession.step_id == run.current_step_id,
        ).order_by(ProjectExecutionSession.id.desc()).first()
    # Legacy sessions can lack a step ID.
    if execution is None and run.id is not None:
        execution = db.query(ProjectExecutionSession).filter(
            ProjectExecutionSession.run_id == run.id,
            ProjectExecutionSession.step_id.is_(None),
        ).order_by(ProjectExecutionSession.id.desc()).first()
    activity = heartbeat = None
    changed = set()
    if execution is not None:
        heartbeat = db.query(ProjectExecutionEvent).filter(
            ProjectExecutionEvent.session_id == execution.id,
            ProjectExecutionEvent.event_type == "heartbeat",
        ).order_by(ProjectExecutionEvent.created_at.desc(), ProjectExecutionEvent.id.desc()).first()
        activity = db.query(ProjectExecutionEvent).filter(
            ProjectExecutionEvent.session_id == execution.id,
            ProjectExecutionEvent.event_type != "heartbeat",
        ).order_by(ProjectExecutionEvent.created_at.desc(), ProjectExecutionEvent.id.desc()).first()
        file_events = db.query(ProjectExecutionEvent).join(
            ProjectExecutionSession, ProjectExecutionSession.id == ProjectExecutionEvent.session_id)
        file_scope = (ProjectExecutionSession.run_id == run.id) if run.id is not None else (ProjectExecutionSession.id == execution.id)
        for event in file_events.filter(
            file_scope,
            ProjectExecutionEvent.event_type.in_(["file_change", "file_changed", "file_updated", "item.completed"]),
        ).all():
            try:
                payload = json.loads(event.payload or "{}")
                path = payload.get("path") or payload.get("file_path")
                if path:
                    changed.add(str(path))
                item = payload.get("item") or {}
                if item.get("type") == "file_change" and item.get("status") in {None, "completed"}:
                    for change in item.get("changes") or []:
                        if isinstance(change, dict) and change.get("path"):
                            changed.add(str(change["path"]))
            except (ValueError, TypeError, AttributeError):
                pass
    if heartbeat is not None:
        reference, timeout, basis = heartbeat.created_at, HEARTBEAT_TIMEOUT_SECONDS, "heartbeat"
    else:
        reference = (activity.created_at if activity else None) or (
            execution.started_at if execution else None) or run.started_at
        timeout, basis = ACTIVITY_TIMEOUT_SECONDS, "activity"
    age = max(0, int((now - reference).total_seconds())) if reference else None
    # A live worker keeps sending heartbeats even while one bash command hangs
    # (runs 393/394: a find across /Users/paul blocked the session for ~15 min
    # with heartbeats still arriving). Also judge the last real output event.
    output_age = None
    if execution is not None:
        last_output = db.query(ProjectExecutionEvent).filter(
            ProjectExecutionEvent.session_id == execution.id,
            ProjectExecutionEvent.event_type.notin_(tuple(_NON_OUTPUT_EVENT_TYPES)),
        ).order_by(ProjectExecutionEvent.created_at.desc(), ProjectExecutionEvent.id.desc()).first()
        output_reference = (last_output.created_at if last_output else None) or execution.started_at
        if output_reference is not None:
            output_age = max(0, int((now - output_reference).total_seconds()))
    active_worker = execution is not None and execution.status in {"running", "queued"}
    waiting_on_human = bool(str(data.get("waiting_kind") or "").strip()) or any(data.get(k) for k in _HUMAN_WAIT_KEYS) \
        or data.get("human_intervention_state") == "needs_human_input"
    stalled = (run.status == "running" and active_worker and not waiting_on_human
               and age is not None and age > timeout)
    output_stalled = (
        run.status == "running" and active_worker and execution is not None
        and execution.status == "running" and not waiting_on_human
        and output_age is not None and output_age > idle_output_timeout_seconds()
    )
    if output_stalled and not stalled:
        stalled = True
        basis = "no_output"
        age = output_age
    repeated_loop = None
    if run.status == "running" and active_worker and execution is not None and not waiting_on_human and not stalled:
        recent_tool_events = (
            db.query(ProjectExecutionEvent)
            .filter(
                ProjectExecutionEvent.session_id == execution.id,
                ProjectExecutionEvent.event_type.in_(_TOOL_CALL_EVENT_TYPES),
            )
            .order_by(ProjectExecutionEvent.created_at.desc(), ProjectExecutionEvent.id.desc())
            .limit(REPEATED_TOOL_CALL_THRESHOLD)
            .all()
        )
        repeated_loop = detect_repeated_tool_call_loop(recent_tool_events)
        if repeated_loop is not None:
            stalled = True
            basis = "repeated_tool_call"
    label = run_label(data, ticket_id=run.ticket_id)
    minutes = max(0, int((now - run.started_at).total_seconds() // 60)) if run.started_at else 0
    kind = str(data.get("waiting_kind") or "")
    recovery = data.get("restart_recovery")
    reason = str(recovery.get("blocked_reason") or "") if isinstance(recovery, dict) else ""
    finished = {"completed": "finished", "failed": "failed", "cancelled": "stopped", "stopped": "stopped"}
    if run.status in finished:
        # A finished run is never "starting the worker"; say how it ended.
        doing = finished[run.status]
        end = getattr(run, "completed_at", None)
        if run.started_at and end:
            minutes = max(0, int((end - run.started_at).total_seconds() // 60))
    elif run.status == "waiting":
        doing = ("paused after restart" + (f": {reason}" if reason else "")) if kind == "restart_recovery" else f"waiting ({kind.replace('_', ' ') or 'checkpoint'})"
    elif stalled:
        doing = (f"Stalled: worker heartbeat missing for {age} seconds" if basis == "heartbeat"
                 else f"Stalled: worker produced no output for {age} seconds" if basis == "no_output"
                 else f"Stalled: worker repeated identical tool call {REPEATED_TOOL_CALL_THRESHOLD} times" if basis == "repeated_tool_call"
                 else f"Stalled: no worker activity for {age} seconds")
    else:
        doing = "doing " + str((activity.message if activity else "") or "starting the worker").strip()[:180]
    handoff = data.get("latest_backend_handoff") or {}
    git_status = data.get("git_status_current") or data.get("git_status_after") or handoff.get("git_status_current") or []
    # A checkout can already be dirty. Report it as modified, never attribute it
    # to this worker without a file-change event.
    files = f"{len(changed)} {'file' if len(changed) == 1 else 'files'} changed" if changed else (f"{len(git_status)} modified files in checkout" if git_status else "no files changed yet")
    if run.status in finished:
        summary = f"{label}: {doing} after {minutes} {'minute' if minutes == 1 else 'minutes'}, {files}."
    else:
        summary = f"{label}: {doing}, {minutes} minutes in, {files}."
    prompt = f"{label}: worker heartbeat stopped. No retry has been started. Safe default if you do nothing: keep monitoring without launching another worker. Inspect or stop the run before retrying."
    stall_type = None
    if stalled:
        stall_type = (
            "repeated_tool_call_loop" if basis == "repeated_tool_call"
            else "heartbeat_timeout" if basis == "heartbeat"
            else "no_output_timeout" if basis == "no_output"
            else "activity_timeout"
        )
    last_activity = None
    if repeated_loop is not None and repeated_loop.get("last_call"):
        last_activity = str(repeated_loop["last_call"])[:200]
    elif activity is not None:
        ev_type = str(getattr(activity, "event_type", "") or "").strip()
        ev_msg = str(getattr(activity, "message", "") or "").strip()
        combined = f"{ev_type}: {ev_msg}" if (ev_type and ev_msg) else (ev_msg or ev_type)
        if combined:
            last_activity = combined[:200]
    backend_id = (
        getattr(execution, "route_backend", None)
        or (data.get("execution_route") or {}).get("backend")
        or None
    )
    return {"status_summary": summary, "stalled": stalled,
            "worker_health": {"state": "stalled" if stalled else "active" if active_worker else "idle",
                              "heartbeat_age_seconds": age, "check_interval_seconds": HEARTBEAT_CHECK_SECONDS,
                              "basis": basis, "timeout_seconds": timeout,
                              "stall_type": stall_type,
                              "last_activity": last_activity,
                              "last_output_age_seconds": output_age,
                              "backend_id": backend_id},
            **({"waiting_prompt": prompt} if stalled else {})}


def check_worker_heartbeats():
    """Persist health annotations, without changing the workflow execution state."""
    from distr.core.db import get_session
    from distr.core.db.workflow import AutoWorkflowRun
    from distr.gui.web.workflow_events import increment_workflow_updated

    changed = False
    post_commit_dispatches: list[tuple[int, int]] = []
    post_commit_events: list[tuple[int | None, str, str, dict]] = []
    with get_session() as db:
        for run in db.query(AutoWorkflowRun).filter(AutoWorkflowRun.status == "running").all():
            # expire_on_commit=False keeps a stale "running" object if briefing
            # committed waiting on another session after this query loaded the row.
            db.refresh(run)
            try:
                data = json.loads(run.run_data or "{}")
            except (ValueError, TypeError):
                logging.getLogger(__name__).warning("Run %s has invalid metadata; heartbeat check skipped", run.id)
                continue
            if not isinstance(data, dict):
                continue
            from distr.core.workflow.checkpoint_gate import (
                checkpoint_gate_awaiting_approval,
                repair_run_checkpoint_waiting,
            )

            if checkpoint_gate_awaiting_approval(run.status, data) or str(run.status or "").lower() != "running":
                repair_run_checkpoint_waiting(run, data)
                changed = True
                continue
            health_report = run_health(db, run, data)
            health = health_report["worker_health"]
            previous = data.get("worker_health") or {}
            if health.get("state") == "stalled":
                from distr.core.db.kanban import ProjectExecutionSession
                from distr.core.workflow.run_control import utc_now_naive as _now
                from distr.core.workflow.stall_recovery import (
                    AUTO_STALL_RECOVERY_SOAK_ENV,
                    auto_stall_recovery_enabled,
                    handle_stalled_run,
                    record_stall_soak_observation,
                )
                if str(os.environ.get(AUTO_STALL_RECOVERY_SOAK_ENV, "") or "").strip().lower() in {
                    "1", "true", "yes", "on",
                }:
                    record_stall_soak_observation(run_id=int(run.id), unsafe=False)

                now_dt = _now()
                stale_sessions = (
                    db.query(ProjectExecutionSession)
                    .filter(
                        ProjectExecutionSession.run_id == int(run.id),
                        ProjectExecutionSession.completed_at.is_(None),
                        ProjectExecutionSession.status.in_(("initializing", "queued", "running", "waiting", "paused")),
                    )
                    .all()
                )
                if auto_stall_recovery_enabled():
                    outcome = handle_stalled_run(
                        db,
                        run,
                        data,
                        health_report=health_report,
                        stale_sessions=stale_sessions,
                        now_dt=now_dt,
                    )
                    action = outcome.get("action")
                    if action not in ("already_handled", "skipped_human_gate"):
                        changed = True
                        if outcome.get("dispatch"):
                            post_commit_dispatches.append(outcome["dispatch"])
                        if outcome.get("audit_entry"):
                            post_commit_events.append((
                                outcome.get("session_id"),
                                str(action),
                                str(outcome["audit_entry"].get("reason") or ""),
                                outcome["audit_entry"],
                            ))
                        if outcome.get("notify_prompt"):
                            try:
                                from distr.core.kanban.ticket_workflow_engagement import notify_ticket_workflow_progress
                                notify_ticket_workflow_progress(
                                    run_id=int(run.id),
                                    body=outcome["notify_prompt"],
                                    state_fingerprint=f"worker_stalled:{run.id}:escalated",
                                    step_id=run.current_step_id,
                                    priority="high",
                                    requires_response=True,
                                )
                            except Exception:
                                pass
                else:
                    for sess in stale_sessions:
                        sess.status = "failed"
                        sess.completed_at = now_dt
                        sess.error_message = "Worker heartbeat stalled; process gone."
                    data["worker_health"] = health
                    data["waiting_kind"] = "worker_stalled"
                    data["waiting_prompt"] = health_report.get("waiting_prompt") or "Worker heartbeat stalled."
                    run.status = "waiting"
                    run.run_data = json.dumps(data)
                    changed = True
                    try:
                        from distr.core.kanban.ticket_workflow_engagement import notify_ticket_workflow_progress
                        notify_ticket_workflow_progress(
                            run_id=int(run.id),
                            body=data["waiting_prompt"],
                            state_fingerprint=f"worker_stalled:{run.id}",
                            step_id=run.current_step_id,
                            priority="high",
                            requires_response=True,
                        )
                    except Exception:
                        pass
            elif previous.get("state") != health["state"]:
                logging.getLogger(__name__).info("Run %s worker heartbeat health: %s (age=%s seconds)",
                                                run.id, health["state"], health["heartbeat_age_seconds"])
                db.refresh(run)
                try:
                    latest = json.loads(run.run_data or "{}")
                except (ValueError, TypeError):
                    latest = data
                if not isinstance(latest, dict):
                    latest = data
                if checkpoint_gate_awaiting_approval(run.status, latest) or str(run.status or "").lower() != "running":
                    repair_run_checkpoint_waiting(run, latest)
                    changed = True
                    continue
                latest["worker_health"] = health
                run.run_data = json.dumps(latest)
                changed = True
        if changed:
            db.commit()
    if post_commit_events:
        from distr.core.workflow.stall_recovery import _record_intervention_event
        for sid, action, reason, audit_entry in post_commit_events:
            _record_intervention_event(session_id=sid, action=action, message=reason, audit_entry=audit_entry)
    if post_commit_dispatches:
        from distr.core.workflow.stall_recovery import dispatch_recovered_step
        for step_id, run_id in post_commit_dispatches:
            try:
                dispatch_recovered_step(step_id, run_id)
            except Exception:
                logging.getLogger(__name__).warning(
                    "H1 autonomous recovery dispatch failed for run=%s step=%s",
                    run_id,
                    step_id,
                    exc_info=True,
                )
    if changed:
        increment_workflow_updated()
    try:
        from distr.core.automation.store import reconcile_stale_automation_runs

        reconcile_stale_automation_runs()
    except Exception:
        logging.getLogger(__name__).warning("Stale automation reconciliation failed", exc_info=True)

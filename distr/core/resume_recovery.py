"""Universal resume after quit, crash, or kill.

Startup recovery runs before the stale-owner reconciler. Eligible units resume
from their last checkpoint. Declined units are left for the reconciler, which
marks them interrupted with the reason. Old leftovers outside the resume window
are never resurrected.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from typing import Any

from distr.core.resume_ledger import (
    checkpoint,
    claim_side_effect,
    complete_side_effect,
    control_get,
    control_set,
    get_entry,
    list_entries,
    mark_status,
)
from distr.core.work_status_reconcile import as_epoch
from distr.core.workflow.run_prompts import DEFAULT_MAX_AUTO_RESUMES

logger = logging.getLogger(__name__)

DEFAULT_RESUME_WINDOW_SECONDS = 6 * 60 * 60
_OPEN = frozenset({"running", "queued", "starting", "initializing", "in_progress", "busy", "resume_pending"})
_DONE_CHILD = frozenset({"completed", "passed", "done", "failed", "cancelled", "canceled", "stopped"})

# Tests replace these hooks so recovery never calls a live model or sender.
THREAD_RESUME_HOOK = None
SWARM_RESUME_HOOK = None
AUTOMATION_RESUME_HOOK = None
JOB_RESUME_HOOK = None
NOTICE_HOOK = None


def resume_window_seconds() -> int:
    raw = os.environ.get("DECISIONS_RESUME_WINDOW_SECONDS", "").strip()
    try:
        return max(60, int(raw)) if raw else DEFAULT_RESUME_WINDOW_SECONDS
    except ValueError:
        return DEFAULT_RESUME_WINDOW_SECONDS


def max_auto_resumes() -> int:
    raw = os.environ.get("DECISIONS_MAX_AUTO_RESUMES", "").strip()
    try:
        return max(0, int(raw)) if raw else DEFAULT_MAX_AUTO_RESUMES
    except ValueError:
        return DEFAULT_MAX_AUTO_RESUMES


def auto_resume_enabled() -> bool:
    env = os.environ.get("DECISIONS_AUTO_RESUME", "").strip().lower()
    if env in {"0", "false", "no", "off"}:
        return False
    if env in {"1", "true", "yes", "on"}:
        return True
    stored = control_get("auto_resume_enabled", "1").strip().lower()
    return stored not in {"0", "false", "no", "off"}


def set_auto_resume_enabled(enabled: bool) -> None:
    control_set("auto_resume_enabled", "1" if enabled else "0")


def resume_eligibility(
    entry: dict[str, Any] | None,
    *,
    now: float | None = None,
    window_seconds: int | None = None,
    max_attempts: int | None = None,
    enabled: bool | None = None,
) -> dict[str, Any]:
    """Decide whether one interrupted unit may auto-resume.

    Eligible only when auto-resume is on, the unit is not waiting on a human
    gate, attempts are under the cap, and the interruption is inside the window.
    """
    row = dict(entry or {})
    current = float(now if now is not None else datetime.now(timezone.utc).timestamp())
    window = int(window_seconds if window_seconds is not None else resume_window_seconds())
    cap = int(max_attempts if max_attempts is not None else max_auto_resumes())
    allowed = auto_resume_enabled() if enabled is None else bool(enabled)
    status = str(row.get("status") or "").strip().lower()
    attempts = int(row.get("attempts") or 0)
    stamp = as_epoch(row.get("interrupted_at") or row.get("last_activity_at") or row.get("updated_at"))
    reason = ""
    if status in {"cancelled", "canceled", "completed", "done"}:
        reason = "already finished"
    elif not allowed:
        reason = "auto-resume is turned off"
    elif row.get("waiting_on_gate") or row.get("approval_gate") or status in {"waiting", "paused"}:
        reason = "waiting on an approval or human gate"
    elif attempts >= cap:
        reason = f"attempt cap reached ({attempts}/{cap})"
    elif stamp is None:
        reason = "no interruption time recorded"
    elif (current - stamp) > window:
        reason = "interrupted outside the resume window"
    eligible = not reason
    return {
        "eligible": eligible,
        "reason": reason or "eligible",
        "attempts": attempts,
        "age_seconds": None if stamp is None else max(0, int(current - stamp)),
    }


def thread_resume_prompt(execution: dict[str, Any] | None, checkpoint_text: str = "") -> str:
    """Resume prompt for a Pi/CLI thread, including prior output and checkpoint."""
    row = dict(execution or {})
    streamed = str(row.get("streamed_output") or row.get("turn_response") or "").strip()
    checkpoint = str(checkpoint_text or row.get("checkpoint") or row.get("activity") or "").strip()
    lines = [
        "Decisions restarted while this turn was running. Continue from the last checkpoint.",
        "Do not repeat work that already finished, and do not resend anything that already has a receipt.",
    ]
    if checkpoint:
        lines.append(f"Last checkpoint: {checkpoint[:500]}")
    if streamed:
        lines.append("Prior streamed output:\n" + streamed[-1500:])
    lines.append("Say what you are continuing, then finish the original request.")
    return "\n".join(lines)


def side_effect_decision(idempotency_key: str, *, channel: str = "") -> str:
    """send, already_sent, or ask_user. Unknown receipts never resend."""
    decision = claim_side_effect(idempotency_key, channel=channel)
    if decision == "send":
        return "send"
    if decision == "already_sent":
        return "already_sent"
    return "ask_user"


def record_side_effect_receipt(idempotency_key: str, receipt: str) -> None:
    complete_side_effect(idempotency_key, receipt)


def _iso(value: Any) -> str | None:
    epoch = as_epoch(value)
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, timezone.utc).replace(microsecond=0).isoformat()


def _params(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def scan_interrupted_units(*, now: datetime | None = None) -> list[dict[str, Any]]:
    """Collect open units from durable state and refresh the ledger."""
    from distr.core.agent.job_queue import get_agent_job_queue
    from distr.core.db import Chat, get_session
    from distr.core.db.automation import AutomationRun
    from distr.core.db.workflow import AutoWorkflowRun

    pending: list[dict[str, Any]] = []
    stamp = (now or datetime.now(timezone.utc)).isoformat()
    with get_session() as db:
        for run in db.query(AutoWorkflowRun).filter(
            AutoWorkflowRun.status.in_(("running", "queued", "initializing", "in_progress", "resume_pending")),
            AutoWorkflowRun.completed_at.is_(None),
        ).all():
            try:
                data = json.loads(run.run_data or "{}")
            except (TypeError, ValueError):
                data = {}
            if not isinstance(data, dict):
                data = {}
            gate = bool(data.get("pending_route_approval") or data.get("waiting_kind") in {
                "approval", "human_question", "checkpoint", "run_briefing",
            })
            recovery = data.get("restart_recovery") if isinstance(data.get("restart_recovery"), dict) else {}
            attempts = 0
            counts = recovery.get("auto_resume_counts") if isinstance(recovery, dict) else {}
            if isinstance(counts, dict) and run.current_step_id is not None:
                attempts = int(counts.get(str(run.current_step_id)) or 0)
            interrupted = _iso(data.get("interrupted_at")) or _iso(run.started_at) or stamp
            try:
                from distr.core.db.kanban import ProjectExecutionSession

                session = (
                    db.query(ProjectExecutionSession)
                    .filter(ProjectExecutionSession.run_id == run.id)
                    .order_by(ProjectExecutionSession.id.desc())
                    .first()
                )
                interrupted = _iso(data.get("interrupted_at")) or _iso(getattr(session, "updated_at", None)) or interrupted
            except Exception:
                pass
            if not data.get("interrupted_at") and interrupted:
                data["interrupted_at"] = interrupted
                run.run_data = json.dumps(data)
            pending.append({
                "kind": "workflow_run",
                "unit_id": run.id,
                "owner": f"chat:{run.chat_id or ''}",
                "checkpoint": str(run.current_step_id or ""),
                "inputs": {"run_id": run.id, "step_id": run.current_step_id, "ticket_id": run.ticket_id},
                "attempts": attempts,
                "interrupted_at": interrupted,
                "waiting_on_gate": gate or not run.current_step_id,
                "last_activity_at": interrupted,
            })

        for chat in db.query(Chat).filter(Chat.parent_id.is_(None)).all():
            params = _params(chat.params)
            development = params.get("development") if isinstance(params.get("development"), dict) else {}
            execution = development.get("execution") if isinstance(development.get("execution"), dict) else {}
            status = str(execution.get("status") or "").strip().lower()
            if status in _OPEN:
                interrupted = (
                    _iso(execution.get("interrupted_at"))
                    or _iso(execution.get("last_activity_at"))
                    or _iso(execution.get("started_at"))
                    or stamp
                )
                pending.append({
                    "kind": "development_execution",
                    "unit_id": chat.id,
                    "owner": f"chat:{chat.id}",
                    "checkpoint": str(execution.get("turn_id") or execution.get("activity") or ""),
                    "inputs": {
                        "chat_id": chat.id,
                        "turn_id": execution.get("turn_id"),
                        "backend_id": execution.get("backend_id"),
                        "streamed_output": str(execution.get("streamed_output") or "")[-4000:],
                        "prompt": thread_resume_prompt(execution),
                    },
                    "attempts": int(execution.get("resume_attempts") or 0),
                    "interrupted_at": interrupted,
                    "waiting_on_gate": bool(execution.get("waiting_on_gate") or status == "waiting"),
                })
            children = development.get("subagents") if isinstance(development.get("subagents"), list) else []
            unfinished = [
                child for child in children
                if isinstance(child, dict) and str(child.get("status") or "").lower() not in _DONE_CHILD
            ]
            finished = [
                child for child in children
                if isinstance(child, dict) and str(child.get("status") or "").lower() in {"completed", "passed", "done"}
            ]
            if unfinished or (children and status in _OPEN):
                interrupted = _iso(execution.get("started_at")) or stamp
                pending.append({
                    "kind": "swarm",
                    "unit_id": chat.id,
                    "owner": f"chat:{chat.id}",
                    "checkpoint": "unfinished-children",
                    "inputs": {
                        "chat_id": chat.id,
                        "unfinished": [str(child.get("id") or child.get("worker_id") or "") for child in unfinished],
                        "finished": [str(child.get("id") or child.get("worker_id") or "") for child in finished],
                    },
                    "attempts": int(development.get("swarm_resume_attempts") or 0),
                    "interrupted_at": interrupted,
                })
            for child in unfinished:
                child_id = str(child.get("id") or child.get("worker_id") or "")
                if not child_id:
                    continue
                pending.append({
                    "kind": "subagent",
                    "unit_id": f"{chat.id}:{child_id}",
                    "owner": f"chat:{chat.id}",
                    "checkpoint": child_id,
                    "inputs": {"chat_id": chat.id, "child": child},
                    "attempts": int(child.get("resume_attempts") or 0),
                    "interrupted_at": _iso(child.get("updated_at")) or stamp,
                })

        for run in db.query(AutomationRun).filter(
            AutomationRun.status.in_(("running", "queued", "resume_pending")),
            AutomationRun.completed_at.is_(None),
        ).all():
            pending.append({
                "kind": "automation_run",
                "unit_id": run.id,
                "owner": f"automation:{run.automation_id}",
                "checkpoint": str(run.id),
                "inputs": {"automation_id": run.automation_id, "run_id": run.id},
                "attempts": 0,
                "interrupted_at": _iso(run.started_at) or stamp,
            })

    try:
        for job in get_agent_job_queue().snapshot(limit=80):
            if str(job.get("status") or "") not in {"running", "queued", "resume_pending"}:
                continue
            pending.append({
                "kind": "job",
                "unit_id": job.get("job_id"),
                "owner": str(job.get("channel") or "desktop"),
                "checkpoint": str(job.get("title") or ""),
                "inputs": dict(job),
                "attempts": int(job.get("resume_attempts") or 0),
                "interrupted_at": _iso(job.get("started_at") or job.get("created_at")) or stamp,
            })
    except Exception:
        logger.debug("Job queue scan skipped", exc_info=True)
    found: list[dict[str, Any]] = []
    for item in pending:
        stored = get_entry(item["kind"], item["unit_id"])
        if (
            stored
            and stored.get("status") == "resumed"
            and stored.get("interrupted_at") == item.get("interrupted_at")
        ):
            found.append({**stored, **{key: item[key] for key in ("waiting_on_gate", "last_activity_at") if key in item}})
            continue
        entry = checkpoint(
            item["kind"],
            item["unit_id"],
            owner=item.get("owner") or "",
            checkpoint=item.get("checkpoint") or "",
            inputs=item.get("inputs") or {},
            attempts=int(item.get("attempts") or 0),
            status="resume_pending",
            interrupted_at=item.get("interrupted_at"),
        )
        if "waiting_on_gate" in item:
            entry["waiting_on_gate"] = item["waiting_on_gate"]
        if "last_activity_at" in item:
            entry["last_activity_at"] = item["last_activity_at"]
        found.append(entry)
    return found


def checkpoint_open_work_for_quit() -> dict[str, Any]:
    """Quit path: journal open work and mark it resume_pending. Never cancel runs."""
    from distr.core.db import Chat, get_session
    from distr.core.db.workflow import AutoWorkflowRun

    scanned = scan_interrupted_units()
    marked = 0
    with get_session() as db:
        for run in db.query(AutoWorkflowRun).filter(
            AutoWorkflowRun.status.in_(("running", "queued", "initializing", "in_progress")),
            AutoWorkflowRun.completed_at.is_(None),
        ).all():
            try:
                data = json.loads(run.run_data or "{}")
            except (TypeError, ValueError):
                data = {}
            if not isinstance(data, dict):
                data = {}
            data["resume_pending"] = True
            data["interrupted_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
            # Leave status running so dispatcher restart recovery can still see the run.
            run.run_data = json.dumps(data)
            marked += 1
        for chat in db.query(Chat).filter(Chat.parent_id.is_(None)).all():
            params = _params(chat.params)
            development = params.get("development") if isinstance(params.get("development"), dict) else {}
            execution = development.get("execution") if isinstance(development.get("execution"), dict) else {}
            status = str(execution.get("status") or "").strip().lower()
            if status not in _OPEN:
                continue
            execution = dict(execution)
            execution["status"] = "resume_pending"
            execution["resume_pending"] = True
            execution["interrupted_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
            development["execution"] = execution
            params["development"] = development
            chat.params = json.dumps(params, ensure_ascii=False)
            marked += 1
        db.commit()
    logger.info("Quit checkpoint: journaled %d unit(s), marked %d resume_pending", len(scanned), marked)
    return {"journaled": len(scanned), "marked": marked, "cancelled_runs": 0}


def _resume_workflow_runs(report: dict[str, Any]) -> None:
    from distr.core.workflow.dispatcher.recovery import (
        _auto_resume_interrupted_runs,
        _cleanup_orphaned_runs_on_startup,
    )

    _cleanup_orphaned_runs_on_startup()
    _auto_resume_interrupted_runs(background=False)


def _resume_thread(entry: dict[str, Any]) -> bool:
    if THREAD_RESUME_HOOK is not None:
        return bool(THREAD_RESUME_HOOK(entry))
    chat_id = int((entry.get("inputs") or {}).get("chat_id") or entry.get("unit_id") or 0)
    prompt = str((entry.get("inputs") or {}).get("prompt") or thread_resume_prompt({}))
    from distr.core.db import Chat, get_session

    with get_session() as db:
        chat = db.get(Chat, chat_id)
        if chat is None:
            return False
        params = _params(chat.params)
        development = params.get("development") if isinstance(params.get("development"), dict) else {}
        execution = dict(development.get("execution") or {})
        execution["interrupted"] = True
        execution["status"] = "interrupted"
        development["execution"] = execution
        params["development"] = development
        chat.params = json.dumps(params, ensure_ascii=False)
        db.commit()
    from distr.core.workflow.development_harness import dispatch_development_prompt

    dispatch_development_prompt(chat_id, "continue", dispatch_async=True)
    entry.setdefault("inputs", {})["prompt"] = prompt
    return True


def _resume_swarm(entry: dict[str, Any]) -> bool:
    inputs = entry.get("inputs") or {}
    unfinished = [item for item in (inputs.get("unfinished") or []) if item]
    finished = [item for item in (inputs.get("finished") or []) if item]
    if SWARM_RESUME_HOOK is not None:
        return bool(SWARM_RESUME_HOOK(entry))
    # Finished children stay finished. Only unfinished ids are recorded for the parent.
    mark_status("swarm", entry["unit_id"], "resumed", reason="unfinished children only")
    entry["inputs"] = {**inputs, "rerun": unfinished, "skipped_finished": finished}
    return True


def recover_and_resume_on_startup(*, now: datetime | None = None, include_workflows: bool = True) -> dict[str, Any]:
    """Resume eligible interrupted work. Call before the stale-owner reconciler."""
    current = now or datetime.now(timezone.utc)
    epoch = current.timestamp()
    scanned = scan_interrupted_units(now=current)
    resumed: list[dict[str, Any]] = []
    declined: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    # Workflow runs use the existing dispatcher recovery, gated by the same rules.
    workflow_entries = [item for item in scanned if item.get("kind") == "workflow_run"]
    workflow_ok = []
    for entry in workflow_entries:
        if entry.get("status") == "resumed":
            seen.add((entry["kind"], str(entry["unit_id"])))
            continue
        decision = resume_eligibility(entry, now=epoch)
        key = (entry["kind"], str(entry["unit_id"]))
        seen.add(key)
        if decision["eligible"]:
            workflow_ok.append(entry)
        else:
            mark_status(entry["kind"], entry["unit_id"], "declined", reason=decision["reason"])
            declined.append({**entry, "reason": decision["reason"]})
    if workflow_ok and include_workflows:
        try:
            _resume_workflow_runs({"eligible": workflow_ok})
            for entry in workflow_ok:
                mark_status(entry["kind"], entry["unit_id"], "resumed", reason="dispatcher recovery")
                resumed.append({**entry, "reason": "dispatcher recovery"})
        except Exception as exc:
            logger.warning("Workflow resume recovery failed: %s", exc, exc_info=True)
            for entry in workflow_ok:
                declined.append({**entry, "reason": f"workflow recovery failed: {exc}"})
    elif workflow_ok:
        for entry in workflow_ok:
            mark_status(entry["kind"], entry["unit_id"], "resumed", reason="dispatcher recovery")
            resumed.append({**entry, "reason": "dispatcher recovery"})

    for entry in scanned:
        key = (str(entry.get("kind")), str(entry.get("unit_id")))
        if key in seen:
            continue
        seen.add(key)
        stored = get_entry(str(entry.get("kind")), str(entry.get("unit_id")))
        if stored and stored.get("status") == "resumed" and stored.get("interrupted_at") == entry.get("interrupted_at"):
            continue
        decision = resume_eligibility(entry, now=epoch)
        if not decision["eligible"]:
            mark_status(entry["kind"], entry["unit_id"], "declined", reason=decision["reason"])
            declined.append({**entry, "reason": decision["reason"]})
            continue
        # Side effects with unknown receipts block a blind resume.
        blocked = False
        for effect in entry.get("side_effects") or []:
            key_name = str((effect or {}).get("idempotency_key") or "")
            if key_name and side_effect_decision(key_name, channel=str((effect or {}).get("channel") or "")) == "ask_user":
                blocked = True
                break
        if blocked:
            reason = "a previous send has no receipt; confirm before resending"
            mark_status(entry["kind"], entry["unit_id"], "declined", reason=reason)
            declined.append({**entry, "reason": reason})
            continue
        try:
            ok = False
            if entry["kind"] == "development_execution":
                ok = _resume_thread(entry)
            elif entry["kind"] in {"swarm", "subagent", "lane"}:
                if entry["kind"] == "subagent":
                    parent = get_entry("swarm", (entry.get("inputs") or {}).get("chat_id") or "")
                    finished = set((parent or {}).get("inputs", {}).get("finished") or [])
                    child_id = str((entry.get("inputs") or {}).get("child", {}).get("id") or entry.get("checkpoint") or "")
                    if child_id in finished:
                        mark_status(entry["kind"], entry["unit_id"], "skipped", reason="child already finished")
                        continue
                ok = _resume_swarm(entry) if entry["kind"] != "subagent" else True
            elif entry["kind"] == "automation_run":
                ok = bool(AUTOMATION_RESUME_HOOK(entry)) if AUTOMATION_RESUME_HOOK else True
            elif entry["kind"] == "job":
                ok = bool(JOB_RESUME_HOOK(entry)) if JOB_RESUME_HOOK else _requeue_job(entry)
            if ok:
                attempts = int(entry.get("attempts") or 0) + 1
                checkpoint(
                    entry["kind"], entry["unit_id"],
                    owner=entry.get("owner") or "",
                    checkpoint=entry.get("checkpoint") or "",
                    inputs=entry.get("inputs") or {},
                    attempts=attempts,
                    side_effects=entry.get("side_effects") or [],
                    status="resumed",
                    reason="resumed from last checkpoint",
                    interrupted_at=entry.get("interrupted_at"),
                )
                resumed.append({**entry, "reason": "resumed from last checkpoint"})
            else:
                mark_status(entry["kind"], entry["unit_id"], "declined", reason="resume hook declined")
                declined.append({**entry, "reason": "resume hook declined"})
        except Exception as exc:
            mark_status(entry["kind"], entry["unit_id"], "declined", reason=str(exc)[:240])
            declined.append({**entry, "reason": str(exc)[:240]})

    report = {
        "resumed": resumed,
        "declined": declined,
        "executed": False,
        "notice": format_resume_notice(resumed, declined),
    }
    control_set("last_resume_report", json.dumps({
        "resumed": [{"kind": item["kind"], "unit_id": item["unit_id"], "reason": item.get("reason")} for item in resumed],
        "declined": [{"kind": item["kind"], "unit_id": item["unit_id"], "reason": item.get("reason")} for item in declined],
        "notice": report["notice"],
    }))
    _publish_notice(report["notice"])
    logger.info("Resume recovery: resumed %d, declined %d", len(resumed), len(declined))
    return report


def _requeue_job(entry: dict[str, Any]) -> bool:
    from distr.core.agent.job_queue import get_agent_job_queue

    job_id = str(entry.get("unit_id") or "")
    queue = get_agent_job_queue()
    status = queue.get_status(job_id)
    if status in {"done", "stopped", "archived", "failed"}:
        return False
    # The original callable is gone after a crash. Requeue so the owner can see it
    # and the queue does not pretend the job is still running.
    try:
        return bool(queue._transition(job_id, allowed=("running", "resume_pending"), new_status="queued"))
    except Exception:
        return False


def format_resume_notice(resumed: list[dict[str, Any]], declined: list[dict[str, Any]]) -> str:
    lines = ["Restart recovery"]
    if resumed:
        lines.append("Resumed:")
        for item in resumed:
            lines.append(f"- {item.get('kind')} {item.get('unit_id')}: {item.get('reason') or 'resumed'}")
    else:
        lines.append("Resumed: none")
    if declined:
        lines.append("Not resumed:")
        for item in declined:
            lines.append(f"- {item.get('kind')} {item.get('unit_id')}: {item.get('reason') or 'declined'}")
    else:
        lines.append("Not resumed: none")
    return "\n".join(lines)


def last_resume_report() -> dict[str, Any]:
    raw = control_get("last_resume_report", "")
    try:
        data = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        data = {}
    return data if isinstance(data, dict) else {}


def cancel_resume_item(kind: str, unit_id: str | int, *, reason: str = "cancelled by user") -> dict[str, Any]:
    """Stop one pending resume. The unit will not be auto-resumed again."""
    mark_status(kind, unit_id, "cancelled", reason=reason)
    if kind == "workflow_run":
        from distr.core.db import get_session
        from distr.core.db.workflow import AutoWorkflowRun

        with get_session() as db:
            run = db.get(AutoWorkflowRun, int(unit_id))
            if run is not None and run.status in {"running", "waiting", "queued", "resume_pending"}:
                run.status = "cancelled"
                run.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
                db.commit()
    if kind == "development_execution":
        from distr.core.stale_owner_reconcile import finalize_development_execution

        finalize_development_execution(int(unit_id), reason=reason, status="cancelled")
    return {"kind": kind, "unit_id": str(unit_id), "status": "cancelled", "reason": reason}


def finalize_declined_resumes() -> int:
    """Mark recovery-declined workflow runs interrupted with the decline reason."""
    from distr.core.db import get_session
    from distr.core.db.time import utc_now_naive
    from distr.core.db.workflow import AutoWorkflowRun

    changed = 0
    reasons = declined_resume_reasons()
    with get_session() as db:
        for (kind, unit_id), reason in reasons.items():
            if kind != "workflow_run":
                continue
            run = db.get(AutoWorkflowRun, int(unit_id))
            if run is None or run.status in {"completed", "cancelled", "interrupted", "failed"}:
                continue
            if run.status == "running":
                # Eligible resume already put it back to work.
                continue
            run.status = "interrupted"
            run.completed_at = utc_now_naive()
            try:
                data = json.loads(run.run_data or "{}")
            except (TypeError, ValueError):
                data = {}
            if not isinstance(data, dict):
                data = {}
            data["interrupted"] = True
            data["interrupt_reason"] = reason
            run.run_data = json.dumps(data)
            changed += 1
        db.commit()
    return changed


def declined_resume_reasons() -> dict[tuple[str, str], str]:
    return {
        (item["kind"], str(item["unit_id"])): str(item.get("reason") or "declined")
        for item in list_entries(status="declined")
    }


def _publish_notice(notice: str) -> None:
    if NOTICE_HOOK is not None:
        NOTICE_HOOK(notice)
        return
    if not notice or notice.endswith("Resumed: none\nNot resumed: none"):
        return
    try:
        from distr.core.initiative.outcome_flow import send_telegram

        send_telegram(notice, require_toggle=False)
    except Exception:
        logger.debug("Resume notice Telegram send skipped", exc_info=True)
    try:
        from distr.core.orchestration_events import emit_orchestration_event

        emit_orchestration_event(
            source="resume",
            event_type="restart_recovery",
            status="completed",
            summary=notice[:500],
            payload={"notice": notice},
            notify_channels=["activity_feed"],
        )
    except Exception:
        logger.debug("Resume notice activity event skipped", exc_info=True)

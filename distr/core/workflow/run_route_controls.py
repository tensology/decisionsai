"""Workflow run model selection and route approval controls extracted from service.py."""

from __future__ import annotations

import logging

import json
import threading
from typing import List, Dict, Any, Optional
from distr.core.db import Chat, get_session
from distr.core.db.workflow import (
    AutoWorkflow,
    AutoWorkflowStep,
    AutoWorkflowVariable,
    AutoWorkflowRun,
    AutoWorkflowStepResult,
    DevelopmentWorkItem,
)
from distr.core.db.kanban import (
    KanbanBoard,
    KanbanTicket,
    KanbanTicketAuditEntry,
    ProjectExecutionEvent,
    ProjectExecutionSession,
)
from distr.gui.web.workflow_events import increment_workflow_updated


logger = logging.getLogger(__name__)

def apply_run_provider_model_selection(
    run_id: int,
    candidate_index: int,
    *,
    synchronous_redispatch: bool = False,
    approved_by: str = "",
    expected_checkpoint: dict | None = None,
) -> Dict[str, Any]:
    """Readiness-check a chosen free model, then resume or offer the next one."""
    from distr.core.workflow.service import _safe_json_loads
    from distr.core.project_cli_backends.provider_preflight import probe_openrouter_model_readiness
    from distr.core.settings import load_settings_from_db
    from distr.core.workflow.run_prompts import real_approver
    from distr.core.workflow.interactions import _checkpoint_scope

    def scope_matches(db,expected):
        try:
            return _checkpoint_scope(db.connection(),int(run_id),require_waiting=False)==expected
        except ValueError:
            return False

    changed={'error':'The provider checkpoint or its work scope changed. Review the current options before choosing again.','status_code':409}

    if not real_approver(approved_by):
        logger.error("Run %s model selection REFUSED: unknown approver (approved_by=%r)", run_id, approved_by)
        return {"error": "Provider swap refused: unknown approver: a provider swap needs the real approver's identity.",
                "status_code": 403, "refused": True}

    with get_session() as db:
        if db.get_bind().dialect.name=='sqlite':db.connection().exec_driver_sql('BEGIN IMMEDIATE')
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
        if not run:
            return {"error": "Run not found", "status_code": 404}
        try:
            original_scope=_checkpoint_scope(db.connection(),int(run_id),require_waiting=False)
        except ValueError:
            return changed
        if expected_checkpoint is not None and original_scope!=expected_checkpoint:
            return changed
        run_data = _safe_json_loads(run.run_data) or {}
        candidates = run_data.get("provider_free_candidates") or []
        if candidate_index < 0 or candidate_index >= len(candidates):
            return {"error": "Free-model candidate not found", "status_code": 404}
        candidate = dict(candidates[candidate_index] or {})
        model = str(candidate.get("model") or "").strip()
        step_id = run.current_step_id

    api_key = str(load_settings_from_db().get("openrouter_key") or "")
    readiness = probe_openrouter_model_readiness(model=model, api_key=api_key)
    if readiness.ready is True:
        with get_session() as db:
            if db.get_bind().dialect.name=='sqlite':db.connection().exec_driver_sql('BEGIN IMMEDIATE')
            if not scope_matches(db,original_scope):return changed
            run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
            latest_data = _safe_json_loads(run.run_data) if run else {}
            retry_candidates = list((latest_data or {}).get("provider_free_candidates") or [])
            paid_fallback = dict((latest_data or {}).get("provider_fallback_route") or {})
            current_route = dict((latest_data or {}).get("execution_route") or {})
            if not paid_fallback:
                paid_fallback = dict(current_route.get("paid_fallback_route") or {})
            if not paid_fallback:
                fallback_chain = [
                    dict(item)
                    for item in (current_route.get("fallback_chain") or [])
                    if isinstance(item, dict) and item.get("automatic", True) is not False
                ]
                paid_fallback = next(
                    (
                        item
                        for item in fallback_chain
                        if str(item.get("backend") or "").strip() == "codex"
                    ),
                    {},
                )
            # Exhausting hosted/local free candidates must end in a visible
            # approval choice, not a dead-end "no route remains" state. Codex
            # is the configured paid escalation before Claude and is never
            # started here without the later approval gate.
            if not paid_fallback and str(current_route.get("backend") or "pi") == "pi":
                paid_fallback = {
                    "backend": "codex",
                    "model": "auto",
                    "automatic": True,
                    "reason": "Free provider candidates exhausted; request approval for the configured Codex escalation.",
                }
        for key in (
            "complexity",
            "step_role",
            "task_profile",
            "evidence_capabilities",
            "required_capabilities",
            "independent_from_role",
            "independent_from_route",
        ):
            if key in current_route and key not in candidate:
                candidate[key] = current_route[key]
        candidate.update({
            "provider_preflight_override": True,
            "source": "provider_preflight_verified_free_model",
            "rationale": f"Selected option {candidate_index + 1}; {readiness.message}",
            "selected_free_candidate_index": candidate_index,
            "free_model_retry_candidates": retry_candidates,
            "paid_fallback_route": paid_fallback,
        })
        with get_session() as db:
            if db.get_bind().dialect.name=='sqlite':db.connection().exec_driver_sql('BEGIN IMMEDIATE')
            if not scope_matches(db,original_scope):return changed
            run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
            if not run:
                return {"error": "Run not found", "status_code": 404}
            data = _safe_json_loads(run.run_data) or {}
            data["pending_route_approval"] = candidate
            data["selected_provider_model_readiness"] = readiness.to_dict()
            run.run_data = json.dumps(data)
            db.flush()
            approved_scope=_checkpoint_scope(db.connection(),int(run_id),require_waiting=False)
            db.commit()
        return apply_run_route_approval(
            run_id,
            approved=True,
            synchronous_redispatch=synchronous_redispatch,
            approved_by=approved_by,
            expected_checkpoint=approved_scope,
        )

    with get_session() as db:
        if db.get_bind().dialect.name=='sqlite':db.connection().exec_driver_sql('BEGIN IMMEDIATE')
        if not scope_matches(db,original_scope):return changed
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
        if not run:
            return {"error": "Run not found", "status_code": 404}
        data = _safe_json_loads(run.run_data) or {}
        candidates = list(data.get("provider_free_candidates") or [])
        failed = dict(candidates[candidate_index] or {})
        failed["readiness_failed"] = True
        failed["readiness"] = readiness.to_dict()
        candidates[candidate_index] = failed
        failed_models = {
            str(item or "").strip().lower()
            for item in (data.get("provider_failed_models") or [])
            if str(item or "").strip()
        }
        if model:
            failed_models.add(model.lower())
        data["provider_failed_models"] = sorted(failed_models)
        remaining = [
            (index, item) for index, item in enumerate(candidates)
            if not (item or {}).get("readiness_failed")
            and str((item or {}).get("model") or "").strip().lower() not in failed_models
        ]
        fallback = data.get("provider_fallback_route") or {}
        if remaining:
            next_index, recommended = remaining[0]
            data["pending_route_approval"] = dict(recommended)
            question = (
                f"Option {candidate_index + 1}, {model}, failed readiness: {readiness.message} "
                f"I recommend option {next_index + 1}, {recommended.get('name') or recommended.get('model')}. "
                "Would you like to try it?"
            )
        elif fallback:
            data["pending_route_approval"] = dict(fallback)
            question = (
                f"{model} failed readiness: {readiness.message} No ranked free candidates remain. "
                f"I recommend {fallback.get('backend') or 'the fallback'} / {fallback.get('model') or 'auto'}. "
                "Would you like to proceed?"
            )
        else:
            question = (
                f"{model} failed readiness: {readiness.message} No ready free or configured fallback remains. "
                "Stop this run or add provider credit and try again."
            )
        data["provider_free_candidates"] = candidates
        data["provider_preflight_prompt"] = question
        data["waiting_prompt"] = question
        data["provider_preflight"] = readiness.to_dict()
        data["waiting_kind"] = "provider_preflight"
        run.run_data = json.dumps(data)
        run.status = "waiting"
        db.commit()

    try:
        from distr.core.kanban.ticket_workflow_engagement import (
            build_operator_waiting_message,
            notify_ticket_workflow_progress,
        )

        safe_question = build_operator_waiting_message(
            workflow_name=str(data.get("workflow_name") or "Workflow"),
            ticket_title=str(data.get("ticket_title") or ""),
            step_name=str(data.get("step_name") or "the current phase"),
            waiting_kind="provider_preflight",
            question=question,
            chat_id=data.get("chat_id"),
            run_id=run_id,
        )

        notify_ticket_workflow_progress(
            run_id=run_id,
            step_id=int(step_id) if step_id else None,
            body=safe_question,
            voice_body=None,
            state_fingerprint=f"provider-model-failed:{run_id}:{candidate_index}:{readiness.http_status}",
            priority="high",
            requires_response=True,
            audible=False,
            allow_voice=False,
        )
    except Exception:
        logger.warning("Could not notify provider model readiness failure", exc_info=True)
    increment_workflow_updated()
    return {
        "success": True,
        "run_id": run_id,
        "status": "waiting",
        "readiness": readiness.to_dict(),
        "message": question,
    }


def apply_run_route_approval(
    run_id: int,
    approved: bool,
    *,
    synchronous_redispatch: bool = False,
    approved_by: str = "",
    expected_checkpoint: dict | None = None,
) -> Dict[str, Any]:
    """Approve or reject a pending orchestrator route override for an active run."""
    from distr.core.workflow.service import _safe_json_loads
    from distr.core.project_cli_backends import normalize_backend_id

    with get_session() as db:
        if db.get_bind().dialect.name=='sqlite':db.connection().exec_driver_sql('BEGIN IMMEDIATE')
        if expected_checkpoint is not None:
            from distr.core.workflow.interactions import _checkpoint_scope
            try:
                current_scope=_checkpoint_scope(db.connection(),int(run_id),require_waiting=False)
            except ValueError:
                current_scope=None
            if current_scope!=expected_checkpoint:
                return {'error':'The route approval checkpoint or its work scope changed. Review its current route.','status_code':409}
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
        if not run:
            return {"error": "Run not found", "status_code": 404}
        run_data = _safe_json_loads(run.run_data) or {}
        pending = run_data.get("pending_route_approval") or {}
        if not isinstance(pending, dict) or not pending:
            return {"error": "No pending route override for this run", "status_code": 409}

        step_id = run.current_step_id
        workflow_id = run.workflow_id
        ticket_id = run.ticket_id
        board_id = run.board_id
        from distr.core.workflow.checkpoint_gate import repair_run_checkpoint_waiting, run_is_waiting_for_approval

        if run_is_waiting_for_approval(run, run_data):
            run_data = repair_run_checkpoint_waiting(run, run_data)
        waiting_kind = str(run_data.get("waiting_kind") or "")
        was_waiting = run.status == "waiting" and waiting_kind in {"route_approval", "provider_preflight"}

        if approved:
            backend_id = normalize_backend_id(str(pending.get("backend") or "").strip() or "pi")
            model = str(pending.get("model") or "auto").strip()
            rationale = str(pending.get("rationale") or "").strip()
            current_route = run_data.get("execution_route") if isinstance(run_data.get("execution_route"), dict) else {}
            failed_backend = normalize_backend_id(str(current_route.get("backend") or "").strip() or "pi")
            failed_model = str(current_route.get("model") or "auto").strip()
            swap_record = None
            from distr.core.workflow.run_prompts import provider_unready_reason, real_approver

            is_swap = backend_id != failed_backend or model != failed_model
            if is_swap or waiting_kind == "provider_preflight":
                # A provider swap is always deliberate: it needs a real approver
                # and a logged reason. Refuse loudly instead of falling back.
                approver = real_approver(approved_by)
                why = (provider_unready_reason(run_data.get("provider_preflight"))
                       if waiting_kind == "provider_preflight" else rationale)
                refusal = ""
                if not approver:
                    refusal = "unknown approver: a provider swap needs the real approver's identity"
                elif is_swap and not why:
                    refusal = "no reason recorded for why the current provider was judged unready"
                if refusal:
                    logger.error("Run %s provider swap %s/%s -> %s/%s REFUSED: %s (approved_by=%r)",
                                 run_id, failed_backend, failed_model, backend_id, model, refusal, approved_by)
                    return {"error": f"Provider swap refused: {refusal}.", "status_code": 403 if not approver else 409,
                            "refused": True}
                approved_by = approver
            if waiting_kind == "provider_preflight":
                from distr.core.workflow.run_prompts import provider_swap_record

                swap_record = provider_swap_record(
                    failed_backend=failed_backend, failed_model=failed_model,
                    to_backend=backend_id, to_model=model,
                    preflight=run_data.get("provider_preflight"), approved_by=approved_by,
                )
                rationale = swap_record["rationale"]
                pending = {**pending, **{key: swap_record[key] for key in
                           ("rationale", "unready_reason", "approved_by", "approved_at")},
                           "reason": rationale}
                logger.info("Run %s provider replacement: %s", run_id, rationale)
            previous_backend = normalize_backend_id(str(current_route.get("backend") or "").strip() or "pi")
            if previous_backend != backend_id:
                # Provider-specific values belong to the route they came from.
                # Carrying Ollama/OpenRouter metadata into a Codex or Cursor
                # approval produces a syntactically valid but incoherent route.
                current_route = dict(current_route)
                for stale_key in (
                    "model_provider",
                    "provider",
                    "base_url",
                    "endpoint",
                    "local",
                    "free",
                ):
                    if stale_key not in pending:
                        current_route.pop(stale_key, None)
            run_data["approved_route_override"] = dict(pending)
            run_data["execution_route"] = {
                **current_route,
                **pending,
                "backend": backend_id,
                "model": model,
                "source": "orchestrator_override",
                "rationale": rationale,
                "reason": rationale,
                "requires_approval": False,
                **({"approved_by": approved_by} if approved_by else {}),
            }
            receipt = dict(run_data.get("route_receipt") or {})
            if receipt:
                receipt.update({"decision_engine": "approved_provider_replacement" if swap_record else "orchestrator_override",
                                "decision_reason": rationale,
                                "selected": {"backend": backend_id, "model": model,
                                             "provider": pending.get("model_provider") or pending.get("provider") or ""}})
                run_data["route_receipt"] = receipt
            if waiting_kind == "provider_preflight" and failed_model:
                # A readiness failure applies to the provider/model, not just
                # one step. Rewrite every still-planned occurrence so approval
                # does not ask the same question again on the next step. Routes
                # using an independent model/provider remain untouched.
                replacement = dict(pending)
                replacement.update({
                    "backend": backend_id,
                    "model": model,
                    "source": "approved_provider_replacement",
                    "requires_approval": False,
                })

                def replace_failed_routes(value: Any) -> Any:
                    if not isinstance(value, dict):
                        return value
                    updated = dict(value)
                    for key, route in list(updated.items()):
                        if not isinstance(route, dict):
                            continue
                        route_backend = normalize_backend_id(
                            str(route.get("backend") or "").strip() or "pi"
                        )
                        route_model = str(route.get("model") or "auto").strip()
                        if route_backend == failed_backend and route_model == failed_model:
                            updated[key] = {
                                **route,
                                **replacement,
                            }
                    return updated

                run_data["step_routes"] = replace_failed_routes(run_data.get("step_routes"))
                run_data["step_role_routes"] = replace_failed_routes(
                    run_data.get("step_role_routes")
                )
                replacements = list(run_data.get("approved_provider_replacements") or [])
                replacements.append(swap_record)
                run_data["approved_provider_replacements"] = replacements
                # A sequential ticket group is one approved delivery plan. A
                # visible provider substitution accepted on its first ticket
                # should remain accepted for the queued tickets instead of
                # asking the same question once per item.
                common_metadata = run_data.get("ticket_group_common_metadata")
                if isinstance(common_metadata, dict):
                    common_metadata = dict(common_metadata)
                    common_metadata["approved_provider_replacements"] = replacements
                    run_data["ticket_group_common_metadata"] = common_metadata
            event_type = "route_approval_granted"
            summary = f"Route override approved by {approved_by or 'unknown approver'}: {backend_id} / {model or 'auto'}"
            if swap_record or is_swap:
                summary = f"Provider swap approved by {approved_by}: {rationale}"
        else:
            event_type = "route_approval_rejected"
            summary = "Route override rejected; policy route will be used."
            run_data.pop("approved_route_override", None)
            run_data["suppress_orchestrator_override"] = True

        run_data.pop("pending_route_approval", None)
        run_data.pop("route_approval_pending", None)
        run_data.pop("provider_preflight_pending", None)
        run_data.pop("provider_preflight_prompt", None)
        run_data.pop("waiting_prompt", None)
        run_data.pop("waiting_result", None)
        run_data.pop("waiting_passed", None)
        run_data["waiting_kind"] = ""
        run.run_data = json.dumps(run_data)

        if was_waiting and step_id:
            step = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == int(step_id)).first()
            if step:
                # run_in_workflow owns the transition to running. Marking it
                # running here makes its idempotency guard suppress the very
                # redispatch this approval is intended to trigger.
                step.status = "pending"
            run.status = "running"
            if run.ticket_id:
                from distr.core.db.kanban import KanbanTicket

                ticket = db.query(KanbanTicket).filter(
                    KanbanTicket.id == int(run.ticket_id)
                ).first()
                if ticket:
                    ticket.workflow_status = "running"
        db.commit()

    try:
        from distr.core.orchestrator import emit_event

        emit_event(
            source="orchestrator",
            event_type=event_type,
            status="approved" if approved else "rejected",
            workflow_id=workflow_id,
            run_id=run_id,
            step_id=step_id,
            ticket_id=ticket_id,
            board_id=board_id,
            summary=summary,
            payload={"pending_route": pending, "approved": approved,
                     "approved_by": approved_by if approved else None},
        )
    except Exception:
        logger.debug("Could not emit route approval event", exc_info=True)
    if approved:
        try:
            # Make every swap visible in the run timeline, not only the bus.
            from distr.core.orchestration_events import emit_orchestration_event

            emit_orchestration_event(
                source="approval", event_type="route_approval_granted", status="approved",
                workflow_id=workflow_id, run_id=run_id, step_id=step_id, ticket_id=ticket_id,
                board_id=board_id, summary=summary,
                payload={"approved_by": approved_by, "reason": pending.get("reason") or pending.get("rationale") or "",
                         "unready_reason": pending.get("unready_reason") or "",
                         "to_backend": pending.get("backend"), "to_model": pending.get("model")},
            )
        except Exception:
            logger.warning("Could not record route approval in the run timeline", exc_info=True)

    increment_workflow_updated()

    redispatched = False
    if was_waiting and step_id:
        try:
            from distr.core.workflow.dispatcher import _dispatch_workflow_step

            if synchronous_redispatch:
                dispatched=_dispatch_workflow_step(int(run_id),int(step_id))
                if isinstance(dispatched,dict) and (dispatched.get('error') or dispatched.get('success') is False):
                    return {**dispatched,'success':False,'approved':approved,'redispatched':False,
                            'error':dispatched.get('error') or dispatched.get('message') or 'The route decision was saved, but the step did not resume.'}
            else:
                threading.Thread(
                    target=_dispatch_workflow_step,
                    args=(int(run_id), int(step_id)),
                    name=f"workflow-route-approval-{run_id}-{step_id}",
                    daemon=True,
                ).start()
            redispatched = True
        except Exception:
            logger.exception("Failed to redispatch workflow step after route approval")
            return {'success':False,'approved':approved,'redispatched':False,'status_code':500,
                    'error':'The route decision was saved, but the step did not resume.'}

    return {
        "success": True,
        "approved": approved,
        "run_id": run_id,
        "redispatched": redispatched,
        "redispatch_mode": "synchronous" if synchronous_redispatch else "background",
        "execution_route": run_data.get("execution_route") or {},
    }

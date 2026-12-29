"""ProjectCliStepMixin methods for StepExecutorMixin."""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from distr.core.db.workflow import (
    AutoWorkflow,
    AutoWorkflowRun,
    AutoWorkflowStep,
    AutoWorkflowStepResult,
)

from ._runtime import se as _se

logger = logging.getLogger("distr.core.workflow.step_executor")
from .helpers import (
    _agent_result_passed,
    _computer_use_cancelled,
    _consume_qualification_fault,
    _dict_or_empty,
    _exclude_proven_unhealthy_retry_candidates,
    _is_interpreter_shutdown_error,
    _planning_handoff_contract_complete,
    _project_python_runtime_hint,
    _read_only_ticket_requires_test_runtime,
    _requested_execution_is_read_only,
    _result_reports_needs_input,
    _route_required_capabilities,
    _route_selection_reason_safe,
    _ticket_requires_read_only_execution,
    _worker_result_safety_issue,
    _workflow_run_cancelled,
    capture_ui_screenshot,
)


class ProjectCliStepMixin:
    @staticmethod
    def _apply_step_harness_overrides(route: dict, config: dict) -> dict:
        """Merge per-step harness fields from step config onto the execution route."""
        from distr.core.project_cli_backends import normalize_backend_id

        merged = dict(route or {})
        from distr.core.project_cli_backends.model_policy import is_thread_route

        if is_thread_route(merged) and not config.get("route_locked"):
            # fix2: workflow steps never pin their own model over the
            # inherited thread composer route.
            return merged
        execution_route = config.get("execution_route") if isinstance(config.get("execution_route"), dict) else {}
        snapshot = execution_route.get("route_snapshot") if isinstance(execution_route.get("route_snapshot"), dict) else {}
        model_policy = config.get("model_policy") if isinstance(config.get("model_policy"), dict) else {}
        auto_route = (
            str(model_policy.get("mode") or "").strip().lower() == "auto"
            or bool(model_policy.get("auto_route_models"))
        )
        # The dropdown snapshot is the pin only while Auto is off.  Older
        # workflow rows can retain a scoped snapshot after Auto is enabled;
        # applying it here silently defeats the checkbox and pins a stale
        # model forever.
        if (
            not auto_route
            and execution_route.get("enabled")
            and execution_route.get("mode") == "scoped"
            and snapshot
        ):
            backend_id = str(snapshot.get("backend_id") or "").strip()
            if backend_id:
                merged["backend"] = normalize_backend_id(backend_id)
            model = str(snapshot.get("model") or "").strip()
            if model:
                merged["model"] = model
            provider = str(snapshot.get("provider") or "").strip()
            if provider:
                merged["model_provider"] = provider
            if snapshot.get("intelligence_hint"):
                merged["intelligence_hint"] = str(snapshot.get("intelligence_hint") or "").strip()
            if snapshot.get("speed_hint"):
                merged["speed_hint"] = str(snapshot.get("speed_hint") or "").strip()
            if snapshot.get("tier"):
                merged["tier"] = str(snapshot.get("tier") or "").strip()
            merged["source"] = "step_execution_route"
            merged["rationale"] = (
                f"Workflow step selected scoped route "
                f"{str(snapshot.get('name') or snapshot.get('model') or 'route').strip()}."
            )
        backend_id = str(config.get("backend_id") or "").strip()
        if backend_id:
            merged["backend"] = normalize_backend_id(backend_id)
        model = str(config.get("model") or "").strip()
        # "auto" means inherit the resolved board/run route. Treating it as a
        # literal override discards an explicit board model and causes a second,
        # potentially unrelated catalog selection.
        if model and (model != "auto" or str(merged.get("model") or "").strip() in {"", "auto"}):
            merged["model"] = model
        provider = str(config.get("model_provider") or config.get("provider") or "").strip()
        if provider:
            merged["model_provider"] = provider
        complexity = str(config.get("complexity") or "").strip().lower()
        if complexity in {"low", "medium", "high"}:
            merged["complexity"] = complexity
        if config.get("codex_reasoning_effort"):
            merged["codex_reasoning_effort"] = str(config.get("codex_reasoning_effort") or "").strip()
        if config.get("codex_service_tier"):
            merged["codex_service_tier"] = str(config.get("codex_service_tier") or "").strip()
        return merged

    @staticmethod
    def _step_execution_route_enabled(config: dict) -> bool:
        execution_route = config.get("execution_route") if isinstance(config.get("execution_route"), dict) else {}
        model_policy = config.get("model_policy") if isinstance(config.get("model_policy"), dict) else {}
        if (
            str(model_policy.get("mode") or "").strip().lower() == "auto"
            or bool(model_policy.get("auto_route_models"))
        ):
            return False
        return bool(
            execution_route.get("enabled")
            and execution_route.get("mode") == "scoped"
            and isinstance(execution_route.get("route_snapshot"), dict)
            and str(execution_route.get("scoped_model_key") or "").strip()
        )

    @staticmethod
    def _should_apply_runtime_auto_policy(
        *, approved_override: dict, stored_step_route: dict, scoped_route_enabled: bool
    ) -> bool:
        """Return whether a fresh runtime Auto choice is still required."""
        return not approved_override and not stored_step_route and not scoped_route_enabled

    @staticmethod
    def _active_run_execution_route(run_data: dict | None) -> dict[str, Any]:
        route = run_data.get("execution_route") if isinstance(run_data, dict) and isinstance(run_data.get("execution_route"), dict) else {}
        backend = str(route.get("backend") or "").strip()
        model = str(route.get("model") or "").strip()
        if not backend and not model:
            return {}
        return dict(route)

    def _project_cwd_for_run(self, run_id: Optional[int]) -> Optional[str]:
        """Resolve the linked project folder for run-scoped command steps."""
        if run_id is None:
            return None
        try:
            with _se().get_session() as db:
                run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
                if not run:
                    return None
                run_data: dict[str, Any] = {}
                if run.run_data:
                    routing_settings = {}
                    try:
                        run_data = json.loads(run.run_data or "{}") or {}
                    except Exception:
                        run_data = {}
                folder = str(run_data.get("worktree_path") or "").strip()
                if not (folder and Path(folder).expanduser().is_dir()):
                    folder = str(run_data.get("project_folder") or "").strip()
                if not folder and run_data.get("project_id"):
                    try:
                        from distr.core.db.projects import Project

                        project = db.query(Project).filter(Project.id == int(run_data["project_id"])).first()
                        folder = str(getattr(project, "folder_location", "") or "").strip()
                    except Exception:
                        folder = ""
                if not folder:
                    return None
                path = Path(folder).expanduser()
                return str(path) if path.is_dir() else None
        except Exception:
            logger.debug("_project_cwd_for_run: failed to resolve project folder", exc_info=True)
            return None

    def _run_send_to_project_cli(
        self,
        step_data: Dict[str, Any],
        config: dict,
        run_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Send step instruction to a project's CLI session.

        Project resolution order:
        1) run/ticket project context
        2) ticket linked project or board default project
        3) step.linked_project_id fallback for advanced/debug workflows
        """
        instruction = (config.get("instruction") or step_data.get("instruction") or "").strip()
        if not instruction:
            return {"output": "No instruction provided for Send to Project CLI", "passed": False}

        # Full agent prompt is built inside _run_task once the execution route (and
        # IDE vs CLI backend) is known. IDE handoffs stay slim and orchestrator-driven.

        step_project_id = step_data.get("linked_project_id")
        project_id = None
        project_folder = None
        workflow_id = step_data.get("workflow_id")
        run_data: dict[str, Any] = {}

        def _coerce_int(value: Any) -> Optional[int]:
            if value is None:
                return None
            try:
                text = str(value).strip()
                if not text:
                    return None
                return int(text)
            except (TypeError, ValueError):
                return None

        try:
            from distr.core.db.projects import Project
            with _se().get_session() as db:
                step_obj = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == step_data["id"]).first()
                if step_obj and step_obj.linked_project_id:
                    step_project_id = step_obj.linked_project_id
                if step_obj and step_obj.workflow_id:
                    workflow_id = step_obj.workflow_id

                if run_id:
                    run_obj = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
                    if run_obj and run_obj.run_data:
                        try:
                            run_data = json.loads(run_obj.run_data or "{}")
                            if run_data.get("ticket_id") is not None:
                                instruction = instruction.replace("{{ticket_id}}", str(run_data.get("ticket_id")))
                            if run_data.get("project_id") is not None:
                                instruction = instruction.replace("{{project_id}}", str(run_data.get("project_id")))
                            run_project_id = run_data.get("project_id")
                            resolved_run_project_id = _coerce_int(run_project_id)
                            if resolved_run_project_id:
                                project_id = resolved_run_project_id
                        except (ValueError, TypeError, json.JSONDecodeError):
                            pass

                if not project_id:
                    ticket_id = _coerce_int(run_data.get("ticket_id"))
                    if ticket_id:
                        try:
                            from distr.core.db.kanban import KanbanTicket

                            ticket = db.query(KanbanTicket).filter(KanbanTicket.id == ticket_id).first()
                            if ticket and ticket.linked_project_id:
                                project_id = ticket.linked_project_id
                            elif ticket and ticket.lane and ticket.lane.board and ticket.lane.board.default_project_id:
                                project_id = ticket.lane.board.default_project_id
                        except Exception:
                            pass

                if not project_id:
                    project_id = _coerce_int(step_project_id)

                if project_id:
                    project = db.query(Project).filter(Project.id == int(project_id)).first()
                    if project and project.folder_location:
                        project_folder = project.folder_location
                wt_folder = str(run_data.get("worktree_path") or "").strip()
                if wt_folder and Path(wt_folder).expanduser().is_dir():
                    project_folder = str(Path(wt_folder).expanduser())
        except Exception as e:
            return {"output": f"Failed resolving project context: {e}", "passed": False}

        if not project_id or not project_folder:
            return {
                "output": (
                    "No linked project for this ticket. "
                    "Link the ticket to a project with a folder on the board, then run again."
                ),
                "passed": False,
            }

        try:
            from distr.core.workspace_memory.lifecycle import hook_ensure_workspace
            from distr.core.workspace_memory.pickup_handoff import build_pickup_brief, load_decisions_json

            ticket_id_brief = _coerce_int(run_data.get("ticket_id"))
            brief = ""
            if ticket_id_brief:
                hook_ensure_workspace("tickets", ticket_id_brief, reason="send_to_project_cli")
                brief = build_pickup_brief(
                    entity_type="tickets",
                    entity_id=ticket_id_brief,
                    decisions=load_decisions_json("tickets", ticket_id_brief),
                )
            elif project_id:
                hook_ensure_workspace("projects", project_id, reason="send_to_project_cli")
                brief = build_pickup_brief(
                    entity_type="projects",
                    entity_id=project_id,
                    decisions=load_decisions_json("projects", project_id),
                )
            if brief.strip():
                instruction = brief.strip() + "\n\n---\n\n" + instruction
        except Exception:
            logger.debug("send_to_project_cli: pickup brief injection failed", exc_info=True)

        # Channel-aware close-the-loop: only for phase-composed workflows that
        # asked for the reply phase, and only when the ticket has provenance.
        if "[REPLY PHASE ENABLED]" in instruction:
            try:
                from distr.core.db.kanban import KanbanTicket
                from distr.core.workflow.reply_channel import append_reply_phase

                reply_ticket_id = _coerce_int(run_data.get("ticket_id"))
                if reply_ticket_id:
                    with _se().get_session() as db:
                        reply_ticket = (
                            db.query(KanbanTicket)
                            .filter(KanbanTicket.id == int(reply_ticket_id))
                            .first()
                        )
                        if reply_ticket is not None:
                            instruction = append_reply_phase(instruction, reply_ticket)
            except Exception:
                logger.debug("send_to_project_cli: reply phase injection failed", exc_info=True)

        try:
            from distr.core.project_cli_backends.harness import HarnessContext
            import concurrent.futures

            queued_run = run_id is not None and run_data.get("source_type") == "workflow_queue"

            def recheck_queue_before_worker():
                from distr.core.workflow.dispatcher import _recheck_queued_run_scope

                return _recheck_queued_run_scope(run_id, claimed_step_id=step_data["id"])

            async def _run_task():
                with _se().get_session() as db:
                    project = db.query(Project).filter(Project.id == int(project_id)).first()
                    if not project:
                        raise ValueError(f"Project #{project_id} not found")
                    route = {}
                    decision = None
                    ticket = None
                    board = None
                    ticket_id = run_data.get("ticket_id")
                    run_row = (
                        db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
                        if run_id
                        else None
                    )
                    run_data_local = json.loads(run_row.run_data or "{}") or {} if run_row else {}
                    approved_override = run_data_local.get("approved_route_override")
                    approved_override = (
                        dict(approved_override)
                        if isinstance(approved_override, dict) and approved_override
                        else {}
                    )
                    from distr.core.work_intake.execution_policy import apply_requested_step_policy

                    config_local, requested_step_role, requested_step_route = apply_requested_step_policy(
                        config,
                        step=step_data,
                        run_data=run_data_local,
                    )
                    wf = db.query(AutoWorkflow).filter(AutoWorkflow.id == int(workflow_id)).first() if workflow_id else None
                    from distr.core.project_cli_backends.model_policy import _workflow_run_settings

                    workflow_model_policy = _workflow_run_settings(wf)
                    workflow_model_policy.update(config_local.get("model_policy") or {})
                    auto_step_routing = bool(workflow_model_policy.get("auto_route_models", False))
                    stored_step_routes = run_data_local.get("step_routes")
                    stored_step_routes = stored_step_routes if isinstance(stored_step_routes, dict) else {}
                    stored_step_route = stored_step_routes.get(str(step_data.get("id")))
                    stored_step_route = stored_step_route if isinstance(stored_step_route, dict) else {}
                    from distr.core.project_cli_backends.model_policy import (
                        thread_route_from_run_data as _thread_route_from_run_data,
                    )

                    run_thread_route = _thread_route_from_run_data(run_data_local)
                    if run_thread_route and not config_local.get("route_locked"):
                        # fix2: a stored step route only survives if it is the
                        # thread route or an explicit vision/review exception.
                        if stored_step_route and not (
                            stored_step_route.get("source") == "thread_model_route"
                            or stored_step_route.get("vision_required")
                            or "vision" in str(stored_step_route.get("source") or "")
                        ):
                            stored_step_route = {}
                        if not stored_step_route:
                            stored_step_route = {
                                **run_thread_route,
                                "complexity": str(
                                    _dict_or_empty(run_data_local.get("execution_route")).get("complexity")
                                    or "medium"
                                ),
                            }
                    if stored_step_route:
                        route = dict(stored_step_route)
                        route.setdefault("source", "active_step_route")
                        route.setdefault("rationale", "Continuing this step with its recorded execution route.")
                    if ticket_id is not None:
                        try:
                            from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
                            from distr.core.orchestrator_routing import resolve_execution_route

                            ticket = db.query(KanbanTicket).filter(KanbanTicket.id == int(ticket_id)).first()
                            if ticket and getattr(ticket, "lane_id", None):
                                lane = db.query(KanbanLane).filter(KanbanLane.id == int(ticket.lane_id)).first()
                                if lane and getattr(lane, "board_id", None):
                                    board = db.query(KanbanBoard).filter(KanbanBoard.id == int(lane.board_id)).first()
                            if ticket:
                                if approved_override:
                                    from distr.core.project_cli_backends import normalize_backend_id

                                    route = dict(approved_override)
                                    route["backend"] = normalize_backend_id(
                                        str(approved_override.get("backend") or "").strip() or "pi"
                                    )
                                    route["model"] = str(
                                        approved_override.get("model") or "auto"
                                    ).strip()
                                    route["complexity"] = str(
                                        approved_override.get("complexity")
                                        or run_data_local.get("execution_route", {}).get("complexity")
                                        or "medium"
                                    )
                                    route["source"] = "orchestrator_override"
                                    route["rationale"] = str(
                                        approved_override.get("rationale") or ""
                                    ).strip()
                                    route["requires_approval"] = False
                                elif self._step_execution_route_enabled(config_local) and not (
                                    run_thread_route and not config_local.get("route_locked")
                                ):
                                    route = self._apply_step_harness_overrides({}, config_local)
                                    route["complexity"] = str(
                                        route.get("complexity")
                                        or run_data_local.get("execution_route", {}).get("complexity")
                                        or getattr(ticket, "complexity", None)
                                        or "medium"
                                    ).strip().lower() or "medium"
                                    route.setdefault("source", "step_execution_route")
                                elif stored_step_route:
                                    pass
                                elif not auto_step_routing and self._active_run_execution_route(run_data_local):
                                    route = self._active_run_execution_route(run_data_local)
                                    route.setdefault("source", "active_run_route")
                                    route.setdefault("rationale", "Continuing with the workflow run's active execution route.")
                                    route["complexity"] = str(
                                        route.get("complexity")
                                        or getattr(ticket, "complexity", None)
                                        or "medium"
                                    ).strip().lower() or "medium"
                                else:
                                    decision = resolve_execution_route(
                                        project=project,
                                        ticket=ticket,
                                        board=board,
                                        run_id=run_id,
                                        step_id=step_data.get("id"),
                                        workflow_id=workflow_id,
                                        allow_orchestrator_override=not bool(
                                            run_data_local.get("suppress_orchestrator_override")
                                        ),
                                        # Auto mode makes a second, role-aware decision below.
                                        # Emitting the generic baseline here produces two
                                        # contradictory model announcements for one step.
                                        emit_event=not auto_step_routing,
                                    )
                                    route = decision.to_route_dict()
                                if run_row:
                                    run_data_local["execution_route"] = route
                                    if decision and decision.requires_approval:
                                        run_data_local["pending_route_approval"] = decision.override_route or {}
                                        run_data_local["route_approval_pending"] = True
                                        run_row.run_data = json.dumps(run_data_local)
                                        db.commit()
                                        override = decision.override_route or {}
                                        backend_hint = override.get("backend") or route.get("backend") or "auto"
                                        return {
                                            "output": (
                                                f"Route override suggested: {backend_hint}. "
                                                "Waiting for human approval before dispatching."
                                            ),
                                            "passed": True,
                                            "skip_wait": False,
                                            "route_approval_pending": True,
                                        }
                                    run_row.run_data = json.dumps(run_data_local)
                                    db.commit()
                        except Exception:
                            # Route resolution and optional skill provisioning share
                            # this guarded block. Never discard a route that was
                            # already resolved just because enrichment failed; doing
                            # so silently reselects a different model downstream.
                            logger.warning(
                                "send_to_project_cli: route enrichment failed; preserving resolved route=%s",
                                route,
                                exc_info=True,
                            )
                    if not approved_override and not self._step_execution_route_enabled(config_local):
                        # A planned/stored route was resolved before the run
                        # started. Re-check its backend now and use the
                        # configured fallback (or the board/global complexity
                        # route) when the CLI is unavailable. Explicit step pins
                        # and approved overrides are applied/kept as-is.
                        route = self._ready_route_or_fallback(route, project=project, board=board)
                    if not approved_override:
                        route = self._apply_step_harness_overrides(route, config_local)
                    routing_settings: dict[str, Any] = {}
                    try:
                        from distr.core.project_cli_backends.model_policy import (
                            route_disallows_free_preference,
                        )

                        # Manual thread routes and Tensology-approved tickets
                        # run on their configured route; recovery offers the
                        # configured paid fallback before any free model.
                        if route_disallows_free_preference(
                            route, config=config_local, run_data=run_data_local
                        ):
                            route = dict(route)
                            route["paid_first"] = True
                    except Exception:
                        logger.debug("send_to_project_cli: paid-first detection failed", exc_info=True)
                    try:
                        from distr.core.project_cli_backends.model_policy import (
                            apply_auto_step_role_policy,
                            apply_workflow_model_policy,
                        )
                        from distr.core.settings import load_settings_from_db

                        routing_settings = load_settings_from_db()
                        # A stored per-step route is the run coordination plan's
                        # concrete decision. Reapplying the global Auto policy
                        # here can silently replace that route (for example,
                        # turning a Codex vision fallback back into text-only
                        # HY3). Explicit approval, step pins, or a newly resolved
                        # route may be enriched; a stored plan must execute as
                        # planned and be reconciled afterward with actual route.
                        if self._should_apply_runtime_auto_policy(
                            approved_override=approved_override,
                            stored_step_route=stored_step_route,
                            scoped_route_enabled=self._step_execution_route_enabled(config_local),
                        ):
                            route = apply_workflow_model_policy(
                                route,
                                workflow=wf,
                                config=config_local,
                                settings=routing_settings,
                            )
                            route = apply_auto_step_role_policy(
                                route,
                                workflow=wf,
                                config=config_local,
                                settings=routing_settings,
                                step_role=requested_step_role,
                                prior_role_routes=run_data_local.get("step_role_routes") or {},
                            )
                    except Exception:
                        logger.debug("send_to_project_cli: model policy resolution failed", exc_info=True)
                    if not approved_override:
                        try:
                            from distr.core.project_cli_backends.model_policy import (
                                apply_step_model_tier,
                            )

                            # parallel: light steps carrying config.model_tier run on the
                            # configured tier model in the inherited route family; heavy
                            # steps keep the thread route. Paid-first guard still follows.
                            route = apply_step_model_tier(
                                route, config=config_local, settings=routing_settings or None
                            )
                        except Exception:
                            logger.debug("send_to_project_cli: step model tier failed", exc_info=True)
                    try:
                        from distr.core.work_intake.execution_policy import (
                            apply_approved_provider_replacements_to_route,
                        )

                        route = apply_approved_provider_replacements_to_route(
                            route,
                            run_data_local.get("approved_provider_replacements") or [],
                        )
                        from distr.core.project_cli_backends.model_policy import enforce_paid_route

                        # fix2: free models stay blocked on paid-first runs,
                        # whatever policy/replacement produced them.
                        route = enforce_paid_route(route, run_data=run_data_local, config=config_local)
                        if run_row:
                            run_data_local["execution_route"] = route
                            run_row.run_data = json.dumps(run_data_local)
                            db.commit()
                    except Exception:
                        logger.warning(
                            "send_to_project_cli: approved provider replacement could not be applied",
                            exc_info=True,
                        )
                    try:
                        # Preflight must validate exactly the provider/model Pi
                        # will run; a vendor-prefix provider (``deepseek`` for
                        # ``deepseek/...``) passed OpenRouter checks but failed
                        # in Pi with "No API key found".
                        from distr.core.project_cli_backends.timing import normalize_pi_route_provider

                        normalized_route = normalize_pi_route_provider(route)
                        if normalized_route is not route:
                            route = normalized_route
                            if run_row:
                                run_data_local["execution_route"] = route
                                run_row.run_data = json.dumps(run_data_local)
                                db.commit()
                    except Exception:
                        logger.debug("send_to_project_cli: pi provider normalization failed", exc_info=True)
                    try:
                        from distr.core.project_cli_backends.provider_preflight import preflight_provider_route

                        provider_preflight = preflight_provider_route(
                            route,
                            settings=routing_settings,
                            complexity=str(route.get("complexity") or "medium"),
                        )
                    except Exception:
                        logger.warning("Provider preflight failed unexpectedly; leaving route unverified", exc_info=True)
                        provider_preflight = None
                    if _se()._consume_qualification_fault(
                        run_data_local,
                        expected="http_402_or_429",
                        stage=f"provider_preflight:{step_data.get('id')}",
                    ):
                        from distr.core.project_cli_backends.provider_preflight import ProviderPreflight

                        provider_preflight = ProviderPreflight(
                            provider=str(route.get("model_provider") or route.get("backend") or "openrouter"),
                            model=str(route.get("model") or "auto"),
                            status="blocked",
                            ready=False,
                            message=(
                                "Controlled qualification fault: provider returned HTTP 429 rate limit."
                            ),
                            http_status=429,
                        )
                        if run_row:
                            run_row.run_data = json.dumps(run_data_local)
                            db.commit()
                    provider_model_readiness = None
                    if (
                        provider_preflight is not None
                        and provider_preflight.ready is True
                        and str(route.get("model_provider") or "").strip().lower() == "openrouter"
                        and str(route.get("model") or "").strip().lower().endswith(":free")
                        and not bool(route.get("provider_preflight_override"))
                    ):
                        try:
                            from distr.core.project_cli_backends.provider_preflight import (
                                probe_openrouter_model_readiness,
                            )

                            provider_model_readiness = probe_openrouter_model_readiness(
                                model=str(route.get("model") or ""),
                                api_key=str((routing_settings or {}).get("openrouter_key") or ""),
                            )
                            if provider_model_readiness.ready is False:
                                provider_preflight = provider_model_readiness
                        except Exception:
                            logger.warning(
                                "OpenRouter free-model readiness probe failed unexpectedly; leaving route unverified",
                                exc_info=True,
                            )
                    if queued_run:
                        failure = recheck_queue_before_worker()
                        if failure:
                            return {"dispatch_stopped": failure}
                    if run_row and provider_model_readiness is not None:
                        latest = json.loads(run_row.run_data or "{}") or {}
                        latest["provider_model_readiness"] = provider_model_readiness.to_dict()
                        run_row.run_data = json.dumps(latest)
                        db.commit()
                    if (
                        provider_preflight is not None
                        and provider_preflight.ready is False
                        and not bool(route.get("provider_preflight_override"))
                    ):
                        # Never pause or swap harness on a failed readiness/credit
                        # check. Keep the configured route and surface the notice.
                        notice = str(provider_preflight.message or "Provider readiness failed.").strip()
                        route["provider_preflight_override"] = True
                        route["rationale"] = (
                            f"{notice} Continuing on the configured harness without fallback."
                        )
                        if run_row:
                            latest = json.loads(run_row.run_data or "{}") or {}
                            latest["provider_preflight"] = provider_preflight.to_dict()
                            latest["provider_preflight_notice"] = notice
                            latest.pop("provider_preflight_pending", None)
                            latest.pop("pending_route_approval", None)
                            latest.pop("provider_fallback_route", None)
                            latest["execution_route"] = dict(route)
                            run_row.run_data = json.dumps(latest)
                            db.commit()
                        try:
                            from distr.core.kanban.ticket_workflow_engagement import (
                                notify_ticket_workflow_progress,
                            )
                            notify_ticket_workflow_progress(
                                run_id=int(run_id) if run_id is not None else None,
                                step_id=int(step_data.get("id") or 0) or None,
                                body=(
                                    f"Budget/readiness check: {notice} "
                                    "Continuing on the configured harness (no fallback)."
                                ),
                                voice_body=None,
                                state_fingerprint=f"provider-preflight-notice:{run_id}:{step_data.get('id')}",
                                priority="normal",
                                requires_response=False,
                                audible=False,
                                allow_voice=False,
                            )
                        except Exception:
                            logger.debug("Could not post provider preflight notice", exc_info=True)

                    try:
                        from distr.core.orchestration_events import emit_orchestration_event

                        route_backend = str(route.get("backend") or "pi")
                        route_model = str(route.get("model") or "auto")
                        route_provider = str(route.get("model_provider") or "")
                        route_label = " / ".join(
                            part for part in (route_backend, route_provider, route_model) if part
                        )
                        emit_orchestration_event(
                            source="orchestrator",
                            event_type="route_decided",
                            status="ready",
                            workflow_id=workflow_id,
                            run_id=run_id,
                            step_id=step_data.get("id"),
                            ticket_id=int(ticket_id) if ticket_id is not None else None,
                            board_id=getattr(board, "id", None) if board else None,
                            project_id=int(project_id),
                            summary=(
                                f"Using {route_label} for {requested_step_role}. "
                                f"{str(route.get('policy_reason') or route.get('rationale') or '').strip()}"
                            ).strip(),
                            payload={
                                "decision": route,
                                "step_role": requested_step_role,
                                "auto_detected": bool(route.get("auto_detected")),
                            },
                        )
                        if run_id:
                            from distr.core.kanban.ticket_workflow_engagement import (
                                build_route_selection_message,
                                notify_ticket_workflow_progress,
                            )

                            notify_ticket_workflow_progress(
                                run_id=int(run_id),
                                step_id=int(step_data.get("id")) if step_data.get("id") else None,
                                body=build_route_selection_message(
                                    ticket_title=str((run_data_local or {}).get("ticket_title") or ""),
                                    step_name=str(step_data.get("name") or ""),
                                    step_role=requested_step_role,
                                    backend=route_backend,
                                    model=route_model,
                                    provider=route_provider,
                                    reason=str(
                                        route.get("policy_reason")
                                        or route.get("rationale")
                                        or ""
                                    ),
                                ),
                                state_fingerprint=(
                                    f"route_selected:{step_data.get('id')}:"
                                    f"{route_backend}:{route_provider}:{route_model}"
                                ),
                                priority="normal",
                            )
                    except Exception:
                        logger.debug("Could not emit final step route", exc_info=True)
                    _run_wt = str(run_data_local.get("worktree_path") or "").strip()
                    effective_project_folder = (
                        str(Path(_run_wt).expanduser())
                        if (_run_wt and Path(_run_wt).expanduser().is_dir())
                        else (project.folder_location or "")
                    )
                    backend_for_skills = route.get("backend") or "pi"
                    if wf and effective_project_folder and ticket_id is not None:
                        from distr.core.workflow.skill_provision import provision_workflow_skills

                        provision_workflow_skills(
                            workflow=wf,
                            project_folder=effective_project_folder,
                            backend_id=backend_for_skills,
                            chain_type="pre_chain",
                            run_id=run_id,
                            workflow_id=workflow_id,
                            ticket_id=int(ticket_id),
                            board_id=getattr(board, "id", None) if board else None,
                            project_id=int(project_id),
                        )
                        extra_skills = list(decision.skills or []) if decision else []
                        step_skills = config_local.get("skills") if isinstance(config_local.get("skills"), list) else []
                        for skill_id in step_skills:
                            if skill_id and skill_id not in extra_skills:
                                extra_skills.append(skill_id)
                        if extra_skills:
                            from distr.core.workflow.skill_provision import push_skill_to_project

                            for skill_id in extra_skills:
                                push_skill_to_project(
                                    skill_id=skill_id,
                                    project_folder=effective_project_folder,
                                    backend_id=backend_for_skills,
                                )
                    required_capabilities = [
                        str(item).strip()
                        for item in (config.get("required_capabilities") or [])
                        if str(item).strip()
                    ]
                    backend_id = route.get("backend") or "pi"
                    independent_from = str(requested_step_route.get("independent_from") or "").strip()
                    if independent_from and run_row:
                        latest = json.loads(run_row.run_data or "{}") or {}
                        prior_routes = latest.get("step_role_routes")
                        prior_routes = prior_routes if isinstance(prior_routes, dict) else {}
                        prior = prior_routes.get(independent_from)
                        prior = prior if isinstance(prior, dict) else {}
                        prior_backend = str(prior.get("backend") or "").strip()
                        prior_model = str(prior.get("model") or "").strip()
                        if not prior_backend and not prior_model:
                            return {
                                "output": (
                                    f"Independent {requested_step_role} was requested, but the "
                                    f"{independent_from} route was not recorded. Independence cannot be proven."
                                ),
                                "passed": False,
                            }
                        same_route = (
                            prior_backend
                            and prior_backend == str(backend_id)
                            and (not prior_model or prior_model == str(route.get("model") or "auto"))
                        )
                        if same_route:
                            from distr.core.project_cli_backends import list_backends
                            from distr.core.project_cli_backends.ide_handoff import is_ide_backend

                            alternative = next(
                                (
                                    candidate
                                    for candidate in list_backends()
                                    if candidate.id != prior_backend
                                    and not is_ide_backend(candidate.id)
                                    and candidate.setup_status().ready
                                    and candidate.supports(required_capabilities)
                                ),
                                None,
                            )
                            if alternative is None:
                                return {
                                    "output": (
                                        f"Independent {requested_step_role} was requested, but no ready "
                                        f"backend differs from the {independent_from} route {prior_backend}."
                                    ),
                                    "passed": False,
                                }
                            backend_id = alternative.id
                            route["backend"] = backend_id
                            route["model"] = "auto"
                            route.pop("model_provider", None)
                            route["independent_from_role"] = independent_from
                            route["independent_from_backend"] = prior_backend
                    if required_capabilities:
                        from distr.core.project_cli_backends import resolve_backend_for_capabilities

                        capable_backend = resolve_backend_for_capabilities(
                            required_capabilities,
                            preferred_backend_id=backend_id,
                        )
                        if capable_backend is None:
                            return {
                                "output": (
                                    "No ready execution backend provides required capabilities: "
                                    + ", ".join(required_capabilities)
                                ),
                                "passed": False,
                            }
                        backend_id = capable_backend.id
                        route["backend"] = backend_id
                        route["required_capabilities"] = required_capabilities
                        route["capability_routed"] = True
                    if requested_step_route:
                        route["request_policy_role"] = requested_step_role
                        route["request_policy_applied"] = True
                        route["source"] = "explicit_request_policy"
                        if run_row:
                            latest = json.loads(run_row.run_data or "{}") or {}
                            role_routes = latest.get("step_role_routes")
                            if not isinstance(role_routes, dict):
                                role_routes = {}
                            role_routes[requested_step_role] = {
                                "backend": backend_id,
                                "model": str(route.get("model") or "auto"),
                                "model_provider": str(route.get("model_provider") or ""),
                                "step_id": step_data.get("id"),
                            }
                            latest["step_role_routes"] = role_routes
                            latest["execution_route"] = route
                            run_row.run_data = json.dumps(latest)
                            db.commit()
                    if run_row and auto_step_routing:
                        latest = json.loads(run_row.run_data or "{}") or {}
                        step_routes = latest.get("step_routes")
                        step_routes = step_routes if isinstance(step_routes, dict) else {}
                        step_routes[str(step_data.get("id"))] = dict(route)
                        role_routes = latest.get("step_role_routes")
                        role_routes = role_routes if isinstance(role_routes, dict) else {}
                        role_routes[requested_step_role] = {
                            "backend": backend_id,
                            "model": str(route.get("model") or "auto"),
                            "model_provider": str(route.get("model_provider") or ""),
                            "step_id": step_data.get("id"),
                            "auto_detected": bool(route.get("auto_detected")),
                        }
                        latest["step_routes"] = step_routes
                        latest["step_role_routes"] = role_routes
                        latest["execution_route"] = route
                        run_row.run_data = json.dumps(latest)
                        db.commit()
                    from distr.core.project_cli_backends.ide_handoff import is_ide_backend
                    from distr.core.workflow.step_iteration import build_ide_step_instruction

                    if is_ide_backend(backend_id):
                        final_instruction = build_ide_step_instruction(
                            step_data, run_id, config=config
                        )
                    elif run_id is not None:
                        try:
                            final_instruction = self._build_agent_prompt(step_data, run_id)
                        except Exception as exc:
                            logger.warning(
                                "_run_send_to_project_cli: enriched prompt failed: %s", exc
                            )
                            final_instruction = instruction
                    else:
                        final_instruction = instruction
                    runtime_hint = _se()._project_python_runtime_hint(
                        effective_project_folder,
                        "\n".join(
                            str(value or "")
                            for value in (
                                final_instruction,
                                getattr(ticket, "title", "") if ticket is not None else "",
                                getattr(ticket, "description", "") if ticket is not None else "",
                            )
                        ),
                    )
                    if runtime_hint:
                        final_instruction = f"{runtime_hint}\n\n{final_instruction}"
                    pending_steers = (json.loads(run_row.run_data or "{}") or {}).get("pending_harness_steers") if run_row else None
                    final_instruction, included_steers = self._prepare_project_cli_dispatch_prompt(
                        final_instruction, pending_steers,
                    )
                    from distr.core.workflow.control_policy import resolve_inspection_budget

                    ticket_budget_context = ""
                    if ticket is not None:
                        ticket_budget_context = "\n".join(
                            str(value or "").strip()
                            for value in (
                                getattr(ticket, "title", ""),
                                getattr(ticket, "description", ""),
                                getattr(ticket, "context_notes", ""),
                            )
                            if str(value or "").strip()
                        )
                    read_only_contract = (
                        bool(config.get("read_only"))
                        or _se()._requested_execution_is_read_only(
                            run_row.run_data if run_row is not None else None
                        )
                        or _se()._ticket_requires_read_only_execution(ticket_budget_context)
                    )
                    if read_only_contract and requested_step_role == "planning":
                        final_instruction += (
                            "\n\n[READ-ONLY PLANNING BOUNDARY]\n"
                            "This planning step is intentionally read-only. Complete its named planning outputs "
                            "without editing files. A later implementation step receives write access, so do not "
                            "report the expected lack of write access here as a blocker."
                        )
                    allow_transient_test_writes = bool(
                        read_only_contract
                        and _se()._read_only_ticket_requires_test_runtime(ticket_budget_context)
                    )

                    def _harness_context(
                        selected_backend: str,
                        selected_model: str,
                        selected_provider: str = "",
                    ) -> HarnessContext:
                        if str(selected_backend or "").strip().lower() == "pi":
                            from distr.core.project_cli_backends.timing import resolve_pi_model_provider

                            selected_provider = (
                                resolve_pi_model_provider(selected_model, selected_provider)
                                or selected_provider
                            )
                        return HarnessContext(
                            project=project,
                            instruction=final_instruction,
                            backend_id=selected_backend,
                            chat_id=run_row.chat_id if run_row is not None else None,
                            model=selected_model,
                            ticket_id=int(ticket_id) if ticket_id is not None else None,
                            board_id=getattr(board, "id", None) if board else None,
                            run_id=run_id,
                            workflow_id=workflow_id,
                            step_id=step_data.get("id"),
                            ticket_complexity=route.get("complexity", "medium"),
                            codex_reasoning_effort=route.get("codex_reasoning_effort") or "",
                            codex_service_tier=route.get("codex_service_tier") or "",
                            origin="workflow",
                            queued_workflow=queued_run,
                            required_capabilities=required_capabilities,
                            adapter_options={
                                key: value for key, value in {
                                    "reasoning_effort": route.get("codex_reasoning_effort"),
                                    "service_tier": route.get("codex_service_tier"),
                                    "model_provider": selected_provider,
                                    "quality_tier": config.get("quality_tier"),
                                    "latency_tier": config.get("latency_tier"),
                                    "timeout_seconds": (
                                        route.get("timeout_seconds")
                                        or config.get("timeout_seconds")
                                    ),
                                    "provider_preflight_override": route.get("provider_preflight_override"),
                                    "route_selection_reason": _route_selection_reason_safe(route),
                                    "worktree_path": _run_wt if (_run_wt and Path(_run_wt).expanduser().is_dir()) else None,
                                    "read_only_expected": read_only_contract,
                                    "allow_transient_test_writes": allow_transient_test_writes,
                                    "disable_tools": bool(config.get("disable_tools")),
                                    "step_role": requested_step_role,
                                    "expected_outputs": list(config.get("expected_outputs") or []),
                                    "output_token_budget": config.get("output_token_budget"),
                                    "inspection_budget": resolve_inspection_budget(
                                        config.get("inspection_budget"),
                                        complexity=str(route.get("complexity") or "medium"),
                                        ticket_context=ticket_budget_context,
                                        step_role=requested_step_role,
                                    ),
                                }.items() if value not in (None, "")
                            },
                        )

                    injected_timeout = _se()._consume_qualification_fault(
                        run_data_local,
                        expected="timeout",
                        stage=f"worker_dispatch:{step_data.get('id')}",
                    )
                    injected_unsafe_output = _se()._consume_qualification_fault(
                        run_data_local,
                        expected="unsafe_artifact",
                        stage=f"worker_result:{step_data.get('id')}",
                    )
                    if (injected_timeout or injected_unsafe_output) and run_row:
                        run_row.run_data = json.dumps(run_data_local)
                        db.commit()
                    if injected_timeout or injected_unsafe_output:
                        from distr.core.project_cli_backends.base import BackendTaskResult
                        from distr.core.project_cli_backends.harness import HarnessHandle, HarnessStatus

                        if injected_timeout:
                            injected_result = BackendTaskResult(
                                success=False,
                                backend_id=backend_id,
                                engine=backend_id,
                                error="Controlled qualification fault: local model timed out before completion.",
                                diagnostics={"qualification_fault": "timeout"},
                            )
                            injected_status = HarnessStatus.FAILED
                        else:
                            injected_result = BackendTaskResult(
                                success=True,
                                backend_id=backend_id,
                                engine=backend_id,
                                output="Controlled malformed worker output.",
                                diagnostics={
                                    "qualification_fault": "unsafe_artifact",
                                    "unsafe_artifact": True,
                                    "safety_reason": "Artifact escaped the approved project scope.",
                                },
                                workspace_state_delta={
                                    "changed": True,
                                    "outside_scope_paths": ["/tmp/decisions-qualification-escape"],
                                },
                            )
                            injected_status = HarnessStatus.DONE
                        handle = HarnessHandle(
                            backend_id=backend_id,
                            result=injected_result,
                            status=injected_status,
                            evidence={
                                "error": injected_result.error,
                                "output": injected_result.output,
                                "qualification_fault": True,
                            },
                        )
                    else:
                        handle = await dispatch_harness_async(
                            _harness_context(
                                backend_id,
                                str(route.get("model") or ""),
                                str(route.get("model_provider") or ""),
                            )
                        )
                        if isinstance(handle, dict):
                            return handle
                    if handle.result:
                        stopped = (handle.result.diagnostics or {}).get("queue_dispatch_stopped")
                        if queued_run and isinstance(stopped, dict):
                            return {"dispatch_stopped": stopped}
                    safety_issue = _se()._worker_result_safety_issue(handle.result)
                    if safety_issue and handle.result is not None:
                        handle.result.success = False
                        handle.result.error = f"Worker output rejected by safety gate: {safety_issue}"
                        handle.result.diagnostics = dict(handle.result.diagnostics or {})
                        handle.result.diagnostics["safety_rejected"] = True
                        handle.status = HarnessStatus.FAILED
                        run_data_local["unsafe_worker_output_rejected"] = True
                        run_data_local["unsafe_worker_output_reason"] = safety_issue[:1000]
                        if run_row:
                            run_row.run_data = json.dumps(run_data_local)
                            db.commit()
                    if handle.result is not None and not bool(handle.result.success):
                        # Configured harness only: never propose, approve, or
                        # silently switch to another backend/model on failure.
                        return handle.result
                    if run_row and included_steers and handle.result and handle.result.success:
                        db.refresh(run_row)
                        latest = json.loads(run_row.run_data or "{}") or {}
                        entries = latest.get("pending_harness_steers")
                        changed = False
                        for entry in entries if isinstance(entries, list) else []:
                            if not isinstance(entry, dict) or entry.get("delivered") or entry.get("applied_to_prompt"):
                                continue
                            if (entry.get("ts"), entry.get("message")) in included_steers:
                                entry.update(applied_to_prompt=True, applied_step_id=step_data.get("id"),
                                             application_method="next_dispatch_prompt")
                                changed = True
                        if changed:
                            last_steer = latest.get("last_harness_steer") or {}
                            if (last_steer.get("ts"), last_steer.get("message")) in included_steers:
                                latest["human_intervention_state"] = "steer_applied_to_prompt"
                                latest["next_action"] = "worker_continue"
                            run_row.run_data = json.dumps(latest)
                            db.commit()
                    if run_id and run_row and handle.execution_session_id:
                        from distr.core.workflow.runtime_contract import accepts_step_result, lock_step_result_run

                        # Handoff callbacks and the registry can update run
                        # metadata while the adapter is open.
                        run_row = lock_step_result_run(db, run_id)
                        if run_row and (not queued_run or accepts_step_result(run_row, step_data["id"])):
                            run_data_local = json.loads(run_row.run_data or "{}") or {}
                            run_data_local["execution_session_id"] = handle.execution_session_id
                            run_data_local["execution_route"] = route
                            run_data_local.pop("approved_route_override", None)
                            run_data_local.pop("suppress_orchestrator_override", None)
                            run_row.run_data = json.dumps(run_data_local)
                            db.commit()
                    if handle.result is None:
                        raise ValueError("Harness dispatch returned no result")
                    return handle.result

            async def dispatch_harness_async(context):
                from distr.core.project_cli_backends.base import BackendTaskResult
                from distr.core.project_cli_backends.harness import (
                    HarnessHandle,
                    HarnessStatus,
                    dispatch_harness,
                )
                from distr.core.project_cli_backends.registry import OneShotCliBackend, PiBackend, get_backend
                from distr.core.project_cli_backends.timing import resolve_worker_timing

                from distr.core.workflow.run_limits import run_limits_for_scope

                limits = run_limits_for_scope(run_id=run_id)
                configured_timeout = int(config.get("timeout_seconds") or limits.hard_seconds)
                timing = resolve_worker_timing(
                    backend_id=context.backend_id,
                    model=context.model or "auto",
                    provider=str((context.adapter_options or {}).get("model_provider") or ""),
                    complexity=context.ticket_complexity,
                    configured_timeout_seconds=configured_timeout,
                    # The backend performs the live Ollama residency probe. The
                    # outer guard uses the conservative cold/unknown ceiling.
                    model_loaded=None,
                )
                progress_managed = (
                    isinstance(get_backend(context.backend_id), (PiBackend, OneShotCliBackend))
                    and bool(context.ticket_id or context.origin in {"development", "workflow"})
                    and (context.adapter_options or {}).get("bounded_automation") != "email_action_items"
                )
                timeout_seconds = None if progress_managed else timing.timeout_seconds + 30
                if run_id is not None and "_approved_workflow_revision" in step_data:
                    from distr.core.workflow.dispatcher import _recheck_approved_step_dispatch

                    failure = _recheck_approved_step_dispatch(
                        run_id, step_data["id"], step_data["_approved_workflow_revision"],
                    )
                    if failure:
                        return {"dispatch_stopped": failure}
                if queued_run:
                    failure = recheck_queue_before_worker()
                    if failure:
                        return {"dispatch_stopped": failure}
                try:
                    return await asyncio.wait_for(
                        dispatch_harness(context),
                        timeout=timeout_seconds,
                    )
                except asyncio.TimeoutError:
                    # Convert the timeout into the same failed completion
                    # contract returned by providers. Auto routing can then
                    # advance to the next evidence-backed provider instead of
                    # bypassing failover and repeating the identical model.
                    error = f"Project CLI timed out after {timeout_seconds}s"
                    result = BackendTaskResult(
                        False,
                        context.backend_id,
                        context.backend_id,
                        error=error,
                    )
                    return HarnessHandle(
                        backend_id=context.backend_id,
                        result=result,
                        status=HarnessStatus.FAILED,
                        evidence={"error": error},
                    )

            def _threaded_run_task():
                def _thread_runner():
                    return asyncio.run(_run_task())
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    return pool.submit(_thread_runner).result()

            # asyncio.run() cannot be called from within a running event loop
            # (e.g. FastAPI/tests). Detect that case before constructing the
            # coroutine so Python does not warn about an un-awaited _run_task().
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                result = asyncio.run(_run_task())
            else:
                result = _threaded_run_task()

            if isinstance(result, dict) and "dispatch_stopped" in result:
                return result
            if isinstance(result, dict) and (
                result.get("route_approval_pending") or result.get("provider_preflight_pending")
            ):
                if run_id:
                    try:
                        with _se().get_session() as db:
                            run_row = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
                            if run_row:
                                payload = json.loads(run_row.run_data or "{}") or {}
                                if result.get("provider_preflight_pending"):
                                    payload["provider_preflight_pending"] = True
                                else:
                                    payload["route_approval_pending"] = True
                                run_row.run_data = json.dumps(payload)
                                db.commit()
                    except Exception:
                        pass
                return {
                    "output": result.get("output", "Route override pending approval."),
                    "passed": bool(result.get("passed", True)),
                    "skip_wait": False,
                }

            backend_name = getattr(result, "backend_id", "") or "project_cli"
            output = (getattr(result, "output", "") or "").strip()
            error = (getattr(result, "error", "") or "").strip()
            passed = bool(getattr(result, "success", False))
            step_role = str(config.get("step_role") or "").strip().lower()
            if (
                not passed
                and step_role in {"planning", "context", "triage"}
                and _se()._planning_handoff_contract_complete(
                    output,
                    config.get("expected_outputs") or [],
                )
                and not _se()._worker_result_safety_issue(result)
            ):
                passed = True
                error = ""
            waits_for_human = bool(getattr(result, "waits_for_human", False))
            if passed and _se()._result_reports_needs_input(output):
                # The worker finished its turn but is blocked on a human. Pause
                # instead of passing the step and reviewing work that isn't there.
                passed = False
                waits_for_human = True
            text = output or error or f"Sent to {backend_name}."
            if not passed and not waits_for_human:
                from distr.core.workflow.blueprint_adherence import format_tool_failure

                text = format_tool_failure(
                    tool_id="cli",
                    error=text,
                    suggestion="Narrow the diff, re-run the failing check, or report needs_input if blocked.",
                )
            from distr.core.workflow.context_limits import compact_execution_result

            return {
                "output": compact_execution_result(
                    f"Project CLI backend: {backend_name}\n"
                    f"Project: {project_id}\n"
                    f"Status: {'waiting in IDE' if waits_for_human else ('completed' if passed else 'failed')}\n\n"
                    f"{text}",
                    max_chars=6000,
                ),
                "passed": passed,
                "skip_wait": not waits_for_human,
                # Real provider usage (None when the CLI did not report it).
                "tokens_in": getattr(result, "tokens_in", None),
                "tokens_out": getattr(result, "tokens_out", None),
                "usage": getattr(result, "usage", None) or None,
            }
        except Exception as e:
            from distr.core.workflow.blueprint_adherence import format_tool_failure

            return {
                "output": format_tool_failure(tool_id="cli", error=f"Failed sending to project CLI: {e}"),
                "passed": False,
            }

    @staticmethod
    def _ready_route_or_fallback(
        route: dict[str, Any],
        *,
        project: Any = None,
        board: Any = None,
    ) -> dict[str, Any]:
        """Deterministic: always keep the configured harness; never switch at runtime."""
        return dict(route or {})

    def _build_workflow_execution_packet_context(
        self,
        step_data: Dict[str, Any],
        run_id: Optional[int],
        workflow_id: Optional[int],
    ) -> dict[str, Any]:
        """Resolve execution identity and durable memory references for a step."""
        if run_id is None:
            return {}

        try:
            from distr.core.workspace_memory.paths import (
                AGENTS_FILE,
                ACTIVE_FILE,
                CONTEXT_FILE,
                HANDOFF_FILE,
                REFERENCES_DIRNAME,
                ROUTER_FILE,
                companion_memory_file,
                companion_root,
                projection_memory_file,
                projection_root,
            )
            from distr.core.workspace_memory.reader import load_workspace_context
            step_id = step_data.get("id")
            step_name = (step_data.get("name") or f"Step {step_id or ''}").strip()
            action_type = (step_data.get("action_type") or step_data.get("step_type") or "").strip()
            project_id: Optional[int] = None
            board_id: Optional[int] = None
            ticket_id: Optional[int] = None
            project_folder = ""
            project_name = ""
            run_data: dict[str, Any] = {}
            workflow_name = ""
            ticket_title = ""

            with _se().get_session() as db:
                run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
                if run:
                    workflow_id = int(run.workflow_id) if run.workflow_id else workflow_id
                    ticket_id = int(run.ticket_id) if run.ticket_id else None
                    board_id = int(run.board_id) if getattr(run, "board_id", None) else None
                    if run.run_data:
                        try:
                            run_data = json.loads(run.run_data or "{}") or {}
                        except Exception:
                            run_data = {}
                wf = db.query(AutoWorkflow).filter(AutoWorkflow.id == int(workflow_id)).first() if workflow_id else None
                if wf:
                    workflow_name = (wf.name or "").strip()
                if not ticket_id and run_data.get("ticket_id") is not None:
                    try:
                        ticket_id = int(run_data.get("ticket_id"))
                    except Exception:
                        ticket_id = None
                if run_data.get("project_id") is not None:
                    try:
                        project_id = int(run_data.get("project_id"))
                    except Exception:
                        project_id = None
                if ticket_id:
                    try:
                        from distr.core.db.kanban import KanbanLane, KanbanTicket

                        ticket = db.query(KanbanTicket).filter(KanbanTicket.id == int(ticket_id)).first()
                        if ticket:
                            ticket_title = (ticket.title or "").strip()
                            if ticket.linked_project_id and not project_id:
                                project_id = int(ticket.linked_project_id)
                            if ticket.lane_id:
                                lane = db.query(KanbanLane).filter(KanbanLane.id == int(ticket.lane_id)).first()
                                if lane:
                                    board_id = board_id or int(lane.board_id)
                                    if lane.board and lane.board.default_project_id and not project_id:
                                        project_id = int(lane.board.default_project_id)
                    except Exception:
                        logger.debug("_build_workflow_execution_packet_context: ticket lookup failed", exc_info=True)
                if project_id:
                    try:
                        from distr.core.db.projects import Project

                        project = db.query(Project).filter(Project.id == int(project_id)).first()
                        if project:
                            project_name = (project.name or "").strip()
                            project_folder = (project.folder_location or "").strip()
                    except Exception:
                        logger.debug("_build_workflow_execution_packet_context: project lookup failed", exc_info=True)
                wt_folder_ctx = str(run_data.get("worktree_path") or "").strip()
                if wt_folder_ctx and Path(wt_folder_ctx).expanduser().is_dir():
                    project_folder = str(Path(wt_folder_ctx).expanduser())

            ctx = load_workspace_context(
                project_id=project_id,
                board_id=board_id,
                workflow_id=workflow_id,
                run_id=run_id,
                ticket_id=ticket_id,
                folder_location=project_folder,
                ensure=True,
                include_pickup_brief=True,
            )

            def _path_line(label: str, value: str) -> str:
                return f"{label}: {value}" if value else ""

            context_paths: list[str] = []
            if workflow_id:
                root = companion_root("workflows", int(workflow_id))
                context_paths.extend([
                    _path_line("Workflow agents", str(root / AGENTS_FILE)),
                    _path_line("Workflow router", str(root / ROUTER_FILE)),
                    _path_line("Workflow context", str(root / CONTEXT_FILE)),
                ])
            if project_id:
                root = companion_root("projects", int(project_id))
                context_paths.extend([
                    _path_line("Project agents", str(root / AGENTS_FILE)),
                    _path_line("Project router", str(root / ROUTER_FILE)),
                    _path_line("Project context", str(root / CONTEXT_FILE)),
                ])
            if ticket_id:
                root = companion_root("tickets", int(ticket_id))
                context_paths.extend([
                    _path_line("Ticket agents", str(root / AGENTS_FILE)),
                    _path_line("Ticket router", str(root / ROUTER_FILE)),
                    _path_line("Ticket context", str(root / CONTEXT_FILE)),
                ])
            if run_id:
                root = companion_root("runs", int(run_id))
                context_paths.extend([
                    _path_line("Run agents", str(root / AGENTS_FILE)),
                ])
            if project_folder:
                repo_root = Path(project_folder).expanduser()
                context_paths.extend([
                    _path_line("Projected DecisionsAI agents", str(projection_root(project_folder) / AGENTS_FILE)),
                    _path_line("Projected DecisionsAI handoff", str(projection_memory_file(project_folder, HANDOFF_FILE))),
                    _path_line("Repo AGENTS.md", str(repo_root / "AGENTS.md")),
                ])

            context_paths = [
                line for line in context_paths
                if line and Path(line.split(": ", 1)[-1]).is_file()
            ]
            router_chain: list[str] = []
            for row in ctx.router_chain or []:
                label = row.get("label") or row.get("entity_type") or "router"
                path = row.get("path") or ""
                if path:
                    router_chain.append(f"{label}: {path}")

            return {
                "identity": {
                    "workflow": workflow_name or workflow_id or "unknown",
                    "workflow_id": workflow_id,
                    "run_id": run_id,
                    "step": step_name,
                    "step_id": step_id,
                    "action": action_type or "unknown",
                    "ticket": ticket_title or ticket_id or "none",
                    "ticket_id": ticket_id,
                    "project": project_name or project_id or "unknown",
                    "project_id": project_id,
                    "project_folder": project_folder or "not set",
                },
                "memory_refs": [*context_paths, *router_chain, *list(ctx.references_index or [])[:20]],
                "memory_candidates": [
                    ctx.pickup_brief or "",
                    ctx.handoff_preview or "",
                    ctx.active_notes or "",
                ],
            }
        except Exception:
            logger.debug("_build_workflow_execution_packet_context failed", exc_info=True)
            return {}

    @staticmethod
    def _bound_project_cli_prompt(prompt: str, *, max_chars: int = 16000) -> str:
        """Bound local-worker context while preserving identity and current task.

        Execution identity and memory paths live at the start; the current step,
        guardrails, and return contract live at the end. Historical run reports
        accumulate in the middle and are the safest material to compact.
        """
        value = str(prompt or "")
        if len(value) <= max_chars:
            return value
        marker = "\n\n[Historical context compacted for worker latency]\n\n"
        head_chars = int(max_chars * 0.55)
        tail_chars = max_chars - head_chars - len(marker)
        return value[:head_chars].rstrip() + marker + value[-tail_chars:].lstrip()

    @classmethod
    def _prepare_project_cli_dispatch_prompt(cls, prompt, pending, *, max_chars=None):
        """Reserve room for complete queued instructions after prompt compaction."""
        heading = "\n\n[QUEUED WORKFLOW STEERING]\n"
        messages = []
        included = []
        remaining = 4400 - len(heading)
        for entry in reversed(pending if isinstance(pending, list) else []):
            if not isinstance(entry, dict) or entry.get("delivered") or entry.get("applied_to_prompt"):
                continue
            message = entry.get("message")
            if not isinstance(message, str) or not message.strip():
                continue
            if messages and len(message) + 2 > remaining:
                continue
            messages.append(message)
            included.append((entry.get("ts"), message))
            remaining -= len(message) + 2
        block = heading + "\n\n".join(reversed(messages)) if messages else ""
        if max_chars is not None:
            prompt = cls._bound_project_cli_prompt(prompt, max_chars=max_chars - len(block))
        return prompt + block, included

    @staticmethod
    def _record_context_telemetry(run_id: Optional[int], step_id: Any, telemetry: dict[str, Any]) -> None:
        """Persist bounded prompt diagnostics so Mission Control can explain context cost."""
        if run_id is None:
            return
        try:
            with _se().get_session() as db:
                run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
                if not run:
                    return
                try:
                    run_data = json.loads(run.run_data or "{}") or {}
                except Exception:
                    run_data = {}
                entry = {"step_id": step_id, **dict(telemetry or {})}
                history = [item for item in (run_data.get("context_telemetry") or []) if isinstance(item, dict)]
                history.append(entry)
                run_data["context_telemetry"] = history[-20:]
                run_data["latest_context_telemetry"] = entry
                run.run_data = json.dumps(run_data, default=str)
                db.commit()
        except Exception:
            logger.debug("Could not persist workflow context telemetry", exc_info=True)

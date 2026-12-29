"""StepExecutorMixin - step-type execution methods (package facade)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from distr.core.db import get_session
from distr.core.db.workflow import (
    AutoWorkflow,
    AutoWorkflowRun,
    AutoWorkflowStep,
    AutoWorkflowStepResult,
)
from distr.core.kanban.result_packet import summarize_packet_for_step_context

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
from .actions import ActionStepMixin
from .agent_step import AgentStepMixin
from .computer_use import ComputerUseStepMixin
from .project_cli import ProjectCliStepMixin


class StepExecutorMixin(
    ProjectCliStepMixin,
    AgentStepMixin,
    ComputerUseStepMixin,
    ActionStepMixin,
):
    """Step-type execution mixin inherited by StepDispatcher."""

    def _execute(self, step_data: Dict[str, Any], run_id: Optional[int]) -> Dict[str, Any]:
        """Route to the correct step-type handler."""
        step_data = self._apply_pending_correction_context(step_data, run_id)
        action_type = step_data["action_type"]
        config = self._build_config(step_data)
        handlers = {
            "execute_code": lambda: self._run_code(step_data, config, run_id=run_id),
            "playwright": lambda: self._run_playwright(step_data, config, run_id=run_id),
            "browser_use": lambda: self._run_browser_use(step_data, config, run_id=run_id),
            "ytdlp": lambda: self._run_ytdlp(config, run_id=run_id),
            "run_command": lambda: self._run_command(config, run_id=run_id),
            "http_request": lambda: self._run_http(config),
            "play_recording": lambda: self._run_recording(step_data, config, run_id=run_id),
            "decision_action": lambda: self._run_decisions_action(step_data, config, run_id=run_id),
            "send_to_project_cli": lambda: self._run_send_to_project_cli(step_data, config, run_id=run_id),
            "agent_instruction": lambda: self._run_agent(step_data, run_id),
            "computer_use": lambda: self._run_computer_use(step_data, config, run_id=run_id),
        }
        handler = handlers.get(action_type)
        if handler is None:
            return {"output": f"Unknown action type: {action_type}", "passed": False}
        wants_ui_capture = self._should_capture_ui_evidence(
            step_data, action_type, config=config, run_id=run_id,
        )
        before_path = None
        if wants_ui_capture:
            before_path = _se().capture_ui_screenshot(
                step_id=int(step_data.get("id") or 0),
                run_id=run_id,
                label="before",
            )
        repo_dir = self._resolve_step_repo_dir(step_data, config, run_id)
        receipt_git_before: Dict[str, Any] = {}
        writer_state: Dict[str, Any] = {"shared_tree": False, "external_writers": []}
        writer_id = f"run:{run_id}:step:{step_data.get('id')}"
        if repo_dir and action_type in {"send_to_project_cli", "agent_instruction", "execute_code", "run_command"}:
            try:
                from distr.core.receipts import capture_git_snapshot

                receipt_git_before = capture_git_snapshot(repo_dir)
            except Exception:
                receipt_git_before = {}
        from distr.core.workflow.step_cache import maybe_replay_cached_step, maybe_store_cached_step

        memo_cache_key, memo_hit = maybe_replay_cached_step(
            action_type=action_type,
            step_data=step_data,
            config=config,
            repo_dir=repo_dir,
            git_snapshot=receipt_git_before,
        )
        if memo_hit is not None:
            return memo_hit
        if repo_dir and receipt_git_before.get("is_git_repo"):
            from distr.core.repo_lock import track_repo_writer

            with track_repo_writer(repo_dir, writer_id) as tracked:
                result = handler()
                writer_state = tracked
        else:
            result = handler()
        if "dispatch_stopped" in result:
            return result
        if wants_ui_capture and not result.get("async"):
            after_path = _se().capture_ui_screenshot(
                step_id=int(step_data.get("id") or 0),
                run_id=run_id,
                label="after",
            )
            result = self._with_ui_screenshot_evidence(
                result=result,
                before_path=before_path,
                after_path=after_path,
                config=config,
            )
        if not result.get("async") and repo_dir and receipt_git_before.get("is_git_repo"):
            self._collect_step_git_receipts(
                run_id=run_id,
                step_data=step_data,
                config=config,
                repo_dir=repo_dir,
                before_snapshot=receipt_git_before,
                result=result,
                shared_tree=bool(writer_state.get("shared_tree")),
                external_writers=list(writer_state.get("external_writers") or []),
            )
        if not result.get("async"):
            maybe_store_cached_step(memo_cache_key, result, config)
            self._consume_power_budget_after_step(run_id, step_data, result)
        return result

    def _resolve_step_repo_dir(
        self,
        step_data: Dict[str, Any],
        config: Dict[str, Any],
        run_id: Optional[int],
    ) -> str:
        """Resolve the project git directory for a workflow step when present."""
        for candidate in (
            config.get("project_folder"),
            config.get("working_directory"),
            config.get("cwd"),
            step_data.get("project_folder"),
        ):
            if candidate and Path(str(candidate)).expanduser().is_dir():
                return str(Path(str(candidate)).expanduser())
        if run_id is not None:
            try:
                from distr.core.db.projects import Project

                with get_session() as db:
                    run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
                    if run and run.run_data:
                        rd = json.loads(run.run_data or "{}") or {}
                        wt = str(rd.get("worktree_path") or "").strip()
                        if wt and Path(wt).expanduser().is_dir():
                            return str(Path(wt).expanduser())
                        pid = rd.get("project_id")
                        if pid:
                            proj = db.query(Project).filter(Project.id == int(pid)).first()
                            if proj and proj.folder_location and Path(proj.folder_location).expanduser().is_dir():
                                return str(Path(proj.folder_location).expanduser())
            except Exception:
                logger.debug("Could not resolve repo dir for run=%s", run_id, exc_info=True)
        return ""

    def _collect_step_git_receipts(
        self,
        *,
        run_id: Optional[int],
        step_data: Dict[str, Any],
        config: Dict[str, Any],
        repo_dir: str,
        before_snapshot: Dict[str, Any],
        result: Dict[str, Any],
        shared_tree: bool = False,
        external_writers: Optional[List[str]] = None,
    ) -> None:
        """Collect and persist git receipts for a completed repo-scoped workflow step."""
        try:
            from distr.core.receipts import (
                capture_git_snapshot,
                collect_git_receipts,
                output_claims_push,
                record_receipts,
            )

            output_text = str((result or {}).get("output") or "")
            contract = config.get("step_contract") if isinstance(config.get("step_contract"), dict) else {}
            check_remote = bool(contract.get("requires_push") or output_claims_push(output_text))
            after_snapshot = capture_git_snapshot(repo_dir)
            receipts = collect_git_receipts(
                before_snapshot,
                after_snapshot,
                repo_dir,
                check_remote=check_remote,
                shared_tree=shared_tree,
                external_writers=external_writers,
            )
            if receipts:
                step_id = int(step_data.get("id")) if step_data.get("id") is not None else None
                record_receipts(
                    receipts,
                    run_id=run_id,
                    step_id=step_id,
                    project_id=config.get("project_id"),
                    ticket_id=config.get("ticket_id"),
                )
        except Exception:
            logger.warning("Could not collect step git receipts for run=%s", run_id, exc_info=True)

    def _consume_power_budget_after_step(
        self,
        run_id: Optional[int],
        step_data: Dict[str, Any],
        result: Dict[str, Any],
    ) -> None:
        """Charge one turn + estimated tokens; emit cost into the execution transcript."""
        if run_id is None:
            return
        try:
            from distr.core.workflow.blueprint_adherence import consume_run_power_budget

            output = str((result or {}).get("output") or "")
            explicit_tokens = int((result or {}).get("tokens_used") or 0)
            tokens_in = (result or {}).get("tokens_in")
            tokens_out = (result or {}).get("tokens_out")
            if not explicit_tokens and (tokens_in is not None or tokens_out is not None):
                explicit_tokens = int(tokens_in or 0) + int(tokens_out or 0)
            # Codex and similar CLIs report input_tokens that already include the
            # cached conversation re-sent every turn. Charge the budget only for
            # new input (input minus cache reads) plus output so a long context
            # is not counted again on each turn.
            usage_info = (result or {}).get("usage")
            if isinstance(usage_info, dict) and tokens_in is not None:
                try:
                    cache_read = int(usage_info.get("cacheRead") or 0)
                    fresh_in = max(0, int(tokens_in or 0) - max(0, cache_read))
                    explicit_tokens = fresh_in + int(tokens_out or 0)
                except (TypeError, ValueError):
                    pass
            # Estimate from output only when the provider reported nothing at all.
            reported_usage = "tokens_used" in (result or {}) or tokens_in is not None or tokens_out is not None
            tokens = max(0, explicit_tokens) if reported_usage else max(500, (len(output) // 4) + 800)
            model_provider = str(
                (result or {}).get("model_provider")
                or (result or {}).get("provider")
                or ""
            )
            with _se().get_session() as db:
                run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
                if not run:
                    return
                try:
                    run_data = json.loads(run.run_data or "{}") or {}
                except Exception:
                    run_data = {}
                if not model_provider:
                    route = run_data.get("execution_route") if isinstance(run_data.get("execution_route"), dict) else {}
                    model_provider = str(route.get("model_provider") or route.get("provider") or "")
                run_data, interrupt = consume_run_power_budget(
                    run_data,
                    turns=1,
                    tokens=tokens,
                    model_provider=model_provider,
                    run_id=int(run_id),
                )
                budget = dict(run_data.get("power_budget") or {})
                if interrupt:
                    run_data["forced_terminal_status"] = "blocked"
                    run_data["terminal_warning"] = str(interrupt.get("reason") or "Spend cap exceeded")
                    run_data["power_budget_interrupt"] = interrupt
                else:
                    run_data.pop("power_budget_pending", None)
                run.run_data = json.dumps(run_data, default=str)
                ledger_ticket_id = int(run.ticket_id) if getattr(run, "ticket_id", None) is not None else None
                db.commit()
            try:
                from distr.core.cost_ledger import record_usage

                tokens_in = (result or {}).get("tokens_in")
                tokens_out = (result or {}).get("tokens_out")
                model_name = str(
                    (result or {}).get("model")
                    or (result or {}).get("model_name")
                    or ((run_data.get("execution_route") or {}) if isinstance(run_data.get("execution_route"), dict) else {}).get("model")
                    or ""
                )
                worker_id = str(
                    (result or {}).get("worker_id")
                    or ((run_data.get("execution_route") or {}) if isinstance(run_data.get("execution_route"), dict) else {}).get("worker_id")
                    or ""
                )
                project_id = None
                for key in ("project_id", "linked_project_id"):
                    raw = run_data.get(key)
                    if raw is not None:
                        try:
                            project_id = int(raw)
                            break
                        except (TypeError, ValueError):
                            pass
                record_usage(
                    run_id=int(run_id),
                    ticket_id=ledger_ticket_id,
                    project_id=project_id,
                    worker_id=worker_id or None,
                    provider=model_provider or None,
                    model=model_name or None,
                    tokens_in=int(tokens_in) if tokens_in is not None else None,
                    tokens_out=int(tokens_out) if tokens_out is not None else None,
                    tokens_total=int(tokens) if tokens else None,
                    source="workflow",
                    step_id=int(step_data.get("id") or 0) or None,
                    metadata={"power_budget_charge": True},
                )
            except Exception:
                logger.debug("cost_ledger.record_usage failed", exc_info=True)
            try:
                from distr.core.orchestration_events import emit_orchestration_event

                emit_orchestration_event(
                    source="workflow",
                    event_type="power_budget_updated",
                    status="ok",
                    workflow_id=step_data.get("workflow_id"),
                    run_id=int(run_id),
                    step_id=int(step_data.get("id") or 0) or None,
                    summary=(
                        f"Power budget {budget.get('turns_used')}/{budget.get('max_turns')} turns, "
                        f"{budget.get('tokens_used')}/{budget.get('max_tokens')} tokens, "
                        f"~${float(budget.get('estimated_cost_usd') or 0):.4f}"
                    ),
                    payload={
                        "power_budget": budget,
                                                "version_pin": (run_data.get("version_pin") if isinstance(run_data.get("version_pin"), dict) else {}),
                    },
                )
            except Exception:
                logger.debug("Could not emit power_budget_updated", exc_info=True)
        except Exception:
            logger.debug("_consume_power_budget_after_step failed", exc_info=True)

    def _should_capture_ui_evidence(
        self,
        step_data: Dict[str, Any],
        action_type: str,
        config: Optional[dict] = None,
        run_id: Optional[int] = None,
    ) -> bool:
        config = config if isinstance(config, dict) else {}
        if config.get("skip_ui_screen_capture"):
            return False
        if run_id and self._run_is_e2e_smoke(run_id):
            return False
        if action_type in {"playwright", "browser_use"} and config.get("headless", True):
            return False
        if action_type in {"computer_use", "playwright", "browser_use"}:
            return True
        if action_type == "agent_instruction":
            return self._is_computer_use_instruction(step_data.get("instruction") or "")
        return bool(config.get("ui_quality_capture") or config.get("capture_ui_evidence"))

    @staticmethod
    def _run_is_e2e_smoke(run_id: int) -> bool:
        try:
            with _se().get_session() as db:
                run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
                if not run:
                    return False
                wf = db.query(AutoWorkflow).filter(AutoWorkflow.id == run.workflow_id).first()
                if not wf:
                    return False
                try:
                    wf_input = json.loads(wf.workflow_input or "{}") or {}
                except Exception:
                    wf_input = {}
                slug = str(wf_input.get("slug") or "").strip().lower()
                if slug in (
                    "dogfood-e2e-smoke",
                    "dogfood-spawn-e2e",
                    "spotify-e2e-ideation",
                    "spotify-e2e-dev",
                    "spotify-e2e-polish",
                ) or wf_input.get("e2e_smoke"):
                    return True
        except Exception:
            return False
        return False

    def _with_ui_screenshot_evidence(
        self,
        *,
        result: Dict[str, Any],
        before_path: Optional[str],
        after_path: Optional[str],
        config: Optional[dict] = None,
    ) -> Dict[str, Any]:
        config = config or {}
        output = (result.get("output") or "").strip()
        evidence_lines: List[str] = []
        if before_path:
            evidence_lines.append(f"Before screenshot: {before_path}")
        else:
            evidence_lines.append("Before screenshot unavailable: automatic capture failed before step execution.")
        if after_path:
            evidence_lines.append(f"After screenshot: {after_path}")
        elif before_path:
            evidence_lines.append("After screenshot unavailable: automatic capture failed after step execution.")
        baseline_name = (config.get("visual_baseline_name") or config.get("baseline_name") or "").strip()
        baseline_id = config.get("visual_baseline_id") or config.get("baseline_set_id")
        baseline_screen = (config.get("baseline_screen_name") or config.get("visual_baseline_screen") or "").strip()
        threshold = config.get("visual_diff_threshold")
        if baseline_name:
            evidence_lines.append(f"Visual baseline: {baseline_name}")
        if baseline_id not in (None, ""):
            evidence_lines.append(f"Visual baseline id: {baseline_id}")
        if baseline_screen:
            evidence_lines.append(f"Baseline screen: {baseline_screen}")
        if threshold not in (None, ""):
            evidence_lines.append(f"Visual diff threshold: {threshold}")
        if evidence_lines:
            result = dict(result)
            result["output"] = "\n".join(evidence_lines + ([output] if output else [])).strip()
        return result

    def _apply_pending_correction_context(
        self,
        step_data: Dict[str, Any],
        run_id: Optional[int],
    ) -> Dict[str, Any]:
        """Prepend auto-dispatched correction instructions to the step when present."""
        if run_id is None:
            return step_data
        try:
            from distr.core.orchestrator import format_correction_instruction

            with _se().get_session() as db:
                run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
                if not run or not run.run_data:
                    return step_data
                run_data = json.loads(run.run_data or "{}")
                pending = run_data.get("pending_correction") or {}
                if int(pending.get("step_id") or 0) != int(step_data.get("id") or 0):
                    return step_data
                packet = pending.get("packet") or {}
                correction_text = format_correction_instruction(packet)
                if not correction_text:
                    return step_data
                existing = (step_data.get("instruction") or "").strip()
                step_data = dict(step_data)
                step_data["instruction"] = f"{correction_text}\n\n{existing}".strip()
                run_data.pop("pending_correction", None)
                run.run_data = json.dumps(run_data)
                db.commit()
                return step_data
        except Exception:
            logger.debug("Could not apply pending correction context", exc_info=True)
        return step_data

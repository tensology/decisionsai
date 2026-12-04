"""AgentStepMixin methods for StepExecutorMixin."""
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


class AgentStepMixin:
    @classmethod
    def _is_computer_use_instruction(cls, instruction: str) -> bool:
        """Heuristic: does this instruction sound like computer/screen control?"""
        tl = instruction.lower()
        return any(kw in tl for kw in cls._CU_KEYWORDS)

    def _run_agent(self, step_data: Dict[str, Any], run_id: Optional[int]) -> Dict[str, Any]:
        """Send instruction to the workflow agent (or main agent as fallback)."""
        step_id = step_data["id"]
        from distr.core.workflow.run_limits import run_limits_for_scope

        limits = run_limits_for_scope(run_id=run_id)
        prompt = self._build_agent_prompt(step_data, run_id)
        run_ctx = self._get_run_context(step_id, run_id)
        step_config = step_data.get("config") if isinstance(step_data.get("config"), dict) else {}
        fresh_agent_context = str(step_config.get("agent_context_mode") or "").strip().lower() == "fresh"

        def save_stop(agent):
            report = getattr(agent, "last_stop_report", None)
            if isinstance(report, dict) and report.get("outcome") == "INCOMPLETE" and run_id:
                with _se().get_session() as db:
                    run = db.get(AutoWorkflowRun, run_id)
                    if run is not None:
                        data = json.loads(run.run_data or "{}")
                        data["last_stop_report"] = report
                        run.run_data = json.dumps(data)

        # Detect computer-use intent from instruction or explicit flag
        raw_instruction = (step_data.get("instruction") or "").strip()
        computer_use = (
            step_data.get("computer_use_mode", False)
            or self._is_computer_use_instruction(raw_instruction)
        )

        if (
            not fresh_agent_context
            and run_ctx is not None
            and run_ctx.workflow_agent is not None
            and run_ctx.event_loop is not None
        ):
            logger.info("_run_agent: using WorkflowAgent for step %s (run_id=%s, computer_use=%s)",
                        step_id, run_id, computer_use)
            if computer_use:
                run_ctx.workflow_agent.enable_computer_use(goal=raw_instruction)
            try:
                run_ctx.workflow_agent._run_limits = limits
                run_ctx.workflow_agent._progress_folder = self._project_cwd_for_run(run_id)
                run_ctx.workflow_agent._progress_chat_id = getattr(run_ctx, "chat_id", None)
                future = asyncio.run_coroutine_threadsafe(
                    run_ctx.workflow_agent.execute(prompt), run_ctx.event_loop)

                def _on_agent_done(fut):
                    from distr.core.workflow.dispatcher import workflow_run_context_is_current

                    if not workflow_run_context_is_current(run_id, run_ctx):
                        logger.info(
                            "Ignoring stale WorkflowAgent callback for run_id=%s step_id=%s",
                            run_id,
                            step_id,
                        )
                        return
                    try:
                        result_text = fut.result(timeout=0)
                        save_stop(run_ctx.workflow_agent)
                        result_text = self._augment_agent_result_with_tool_evidence(
                            result_text, run_ctx.workflow_agent,
                        )
                        passed = _se()._agent_result_passed(result_text)
                        self._record_result_and_route(step_id, run_id=run_id,
                                                      result_text=result_text, passed=passed)
                    except asyncio.CancelledError:
                        # Agent was cancelled by timeout watchdog — already handled
                        pass
                    except Exception as exc:
                        save_stop(run_ctx.workflow_agent)
                        logger.error("WorkflowAgent failed for step %s: %s", step_id, exc)
                        self._record_result_and_route(step_id, run_id=run_id,
                                                      result_text=str(exc), passed=False)

                future.add_done_callback(_on_agent_done)

                return {"async": True, "message": "Step dispatched to WorkflowAgent."}
            except Exception as e:
                logger.error("Failed to dispatch step %s to WorkflowAgent: %s", step_id, e)
                return {"output": str(e), "passed": False}

        # Fallback: no per-run event loop / shared WorkflowAgent — execute synchronously
        # in a worker thread. WorkflowAgent still loads the standard tool set (via
        # load_tools + optional cache warmup); prefer start_workflow_run() for async
        # dispatch and a persistent agent loop when available.
        logger.info(
            "_run_agent: using fresh threaded WorkflowAgent for step %s (run_id=%s, explicitly_fresh=%s).",
            step_id,
            run_id,
            fresh_agent_context,
        )
        # Must run in a background thread since we may be inside an existing
        # event loop (e.g. FastAPI uvicorn loop). We can't call
        # loop.run_until_complete() when another loop is running.
        try:
            from distr.core.workflow_agent import WorkflowAgent
            import concurrent.futures
            agent = WorkflowAgent()
            agent._run_limits = limits
            agent._progress_folder = self._project_cwd_for_run(run_id)
            agent._progress_chat_id = getattr(run_ctx, "chat_id", None)
            if computer_use:
                agent.enable_computer_use(goal=raw_instruction)

            def _run_agent_sync():
                """Run agent.execute() in an isolated thread with its own loop."""
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                try:
                    return loop.run_until_complete(agent.execute(prompt))
                finally:
                    loop.close()
                    agent.shutdown()

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(_run_agent_sync)
                result_text = future.result()
                save_stop(agent)

            if not result_text or not result_text.strip():
                result_text = "Step completed with no output."
            passed = _se()._agent_result_passed(result_text)
            self._record_result_and_route(step_id, run_id=run_id,
                                          result_text=result_text, passed=passed)
            return {"output": result_text, "passed": passed}
        except Exception as e:
            if "agent" in locals():
                save_stop(agent)
            if _se()._is_interpreter_shutdown_error(e):
                # A daemon workflow callback can lose the race with Python
                # teardown. Do not write a bogus failed step or wake the Qt
                # bridge after the process has already committed to exit.
                logger.debug(
                    "WorkflowAgent fallback ended during interpreter shutdown for step %s",
                    step_id,
                )
                return {
                    "output": "Agent dispatch stopped during application shutdown.",
                    "passed": False,
                    "shutdown": True,
                }
            logger.error("WorkflowAgent fallback failed for step %s: %s", step_id, e)
            # Last resort: record failure so the workflow doesn't stall forever
            self._record_result_and_route(step_id, run_id=run_id,
                                          result_text=f"Agent dispatch failed: {e}", passed=False)
            return {"output": f"Agent dispatch error: {e}", "passed": False}

    def _build_agent_prompt(self, step_data: Dict[str, Any], run_id: Optional[int]) -> str:
        """Build the prompt for the WorkflowAgent, enriched with full context.

        Uses the shared ``assemble_step_context`` and ``build_step_context_prompt``
        infrastructure so the dispatcher path (web UI) gets the same context
        awareness as the orchestration path (Qt app).

        Includes: workflow description, context rules, workflow input, prior step
        results, user feedback from wait_for_continue steps, step position,
        variable resolution, and step description.
        """
        from distr.core.workflow.context_limits import (
            extract_artifact_paths_from_result,
            truncate_step_result,
        )
        step_id = step_data["id"]
        workflow_id = step_data.get("workflow_id")

        # ── Load workflow-level context ──
        workflow_description = ""
        context_rules = ""
        workflow_input_context = ""
        submitted_request = ""
        prior_results: List[Dict[str, str]] = []
        total_steps = 1
        step_index = 0
        continuation_input = ""
        coordination_map = ""
        wf = None
        step_obj = None
        try:
            with _se().get_session() as db:
                wf = db.query(AutoWorkflow).filter(
                    AutoWorkflow.id == workflow_id).first()
                step_obj = db.query(AutoWorkflowStep).filter(
                    AutoWorkflowStep.id == step_id).first()

                if wf:
                    workflow_description = wf.description or ""
                    context_rules = getattr(wf, 'context_rules', None) or ""
                    try:
                        from distr.core.workflow.service import build_combined_context_rules
                        context_rules = build_combined_context_rules(workflow_id, context_rules)
                    except Exception as ce:
                        logger.debug("_build_agent_prompt: failed to combine context items: %s", ce)
                    try:
                        from distr.core.workflow.standards_memory import build_standards_context

                        board_id_for_standards = None
                        include_ui_standards = True
                        if run_id is not None:
                            run_row = db.query(AutoWorkflowRun).filter(
                                AutoWorkflowRun.id == int(run_id)
                            ).first()
                            if run_row and run_row.board_id:
                                board_id_for_standards = int(run_row.board_id)
                            if run_row:
                                try:
                                    run_payload = json.loads(run_row.run_data or "{}") or {}
                                    execution_profile = run_payload.get("ticket_execution_profile") or {}
                                    if isinstance(execution_profile, dict):
                                        include_ui_standards = bool(
                                            execution_profile.get("ui_evidence_required")
                                        )
                                except Exception:
                                    pass
                        context_rules = build_standards_context(
                            context_rules,
                            board_id=board_id_for_standards,
                            include_ui_standards=include_ui_standards,
                        )
                    except Exception as ce:
                        logger.debug("_build_agent_prompt: failed to add standards memory: %s", ce)
                    all_steps = sorted(wf.steps, key=lambda s: s.position)
                    total_steps = len(all_steps)
                    for i, s in enumerate(all_steps):
                        if s.id == step_id:
                            step_index = i
                            break

        except Exception as e:
            logger.debug("_build_agent_prompt: failed to load workflow/step objects: %s", e)

        # ── Build prior results from step result history ──
        if run_id is not None:
            try:
                with _se().get_session() as db:
                    results = (
                        db.query(AutoWorkflowStepResult)
                        .filter(AutoWorkflowStepResult.run_id == run_id)
                        .order_by(AutoWorkflowStepResult.created_at)
                        .all()
                    )
                    for sr in results:
                        if sr.step_id == step_id:
                            continue  # Skip the current step
                        s = sr.step
                        title = s.name if s else f"Step {sr.step_id}"
                        result = (sr.agent_response or "").strip()
                        if result:
                            truncated = truncate_step_result(result)
                            paths = extract_artifact_paths_from_result(result)
                            entry: Dict[str, Any] = {
                                "title": title,
                                "result": truncated,
                                "raw_result": result,
                                "step_type": s.action_type if s else "agent_instruction",
                            }
                            if paths:
                                entry["artifact_paths"] = paths
                            prior_results.append(entry)
            except Exception as e:
                logger.debug("_build_agent_prompt: failed to load prior results: %s", e)

            # ── Load user feedback from a preceding wait step ──
            try:
                with _se().get_session() as db:
                    run = db.query(AutoWorkflowRun).filter(
                        AutoWorkflowRun.id == run_id).first()
                    if run and run.run_data:
                        run_data = json.loads(run.run_data or "{}")
                        try:
                            from distr.core.workflow.coordination_plan import render_coordination_map

                            coordination_map = render_coordination_map(
                                run_data.get("coordination_plan") or {},
                                current_step_id=step_id,
                            )
                        except Exception:
                            coordination_map = ""
                        feedback = run_data.get("feedback", "")
                        if feedback and feedback.strip():
                            continuation_input = feedback.strip()
            except Exception as e:
                logger.debug("_build_agent_prompt: failed to load feedback: %s", e)
            # ── Load structured ticket context (if run metadata has ticket_id) ──
            try:
                with _se().get_session() as db:
                    run = db.query(AutoWorkflowRun).filter(
                        AutoWorkflowRun.id == run_id).first()
                    if run and run.run_data:
                        run_data = json.loads(run.run_data or "{}")
                        # Prefer direct column (always set) over JSON metadata field
                        submitted_request = str(run_data.get("submitted_context") or "")
                        workflow_input_context = submitted_request.strip()
                        ticket_id = run.ticket_id or run_data.get("ticket_id")
                        if ticket_id:
                            try:
                                from distr.core.kanban.ticket_cli_context import (
                                    build_kanban_ticket_cli_instruction,
                                )
                                ticket_ctx = build_kanban_ticket_cli_instruction(
                                    db,
                                    int(ticket_id),
                                    project_name=(run_data.get("project_name") or ""),
                                    project_folder=(run_data.get("project_folder") or ""),
                                    project_id=run_data.get("project_id"),
                                    max_total_chars=4500,
                                )
                                if ticket_ctx and ticket_ctx.strip():
                                    if workflow_input_context:
                                        workflow_input_context = (
                                            workflow_input_context
                                            + "\n\n"
                                            + ticket_ctx.strip()
                                        )
                                    else:
                                        workflow_input_context = ticket_ctx.strip()
                            except Exception as ce:
                                logger.debug("_build_agent_prompt: ticket context assembly failed: %s", ce)
                        result_packet = run_data.get("result_packet") or {}
                        packet_context = summarize_packet_for_step_context(result_packet)
                        packet_has_delta = bool(
                            ((result_packet.get("changes") or {}).get("change_summary") or [])
                            or ((result_packet.get("execution") or {}).get("action_trace") or [])
                            or ((result_packet.get("execution") or {}).get("validation_snapshots") or [])
                            or (result_packet.get("artifacts") or {})
                            or str(result_packet.get("status") or "").lower()
                            not in {"", "running", "queued"}
                        )
                        # A fresh "workflow started" packet carries no delivery
                        # state and only repeats identity on the first step.
                        if packet_context and (step_index > 0 or packet_has_delta):
                            if workflow_input_context:
                                workflow_input_context = (
                                    workflow_input_context + "\n\n" + packet_context
                                )
                            else:
                                workflow_input_context = packet_context
                        developer_context = run_data.get("developer_context")
                        if developer_context:
                            try:
                                from distr.core.developer_context import (
                                    format_developer_context_dict_for_prompt,
                                )

                                developer_context_text = (
                                    format_developer_context_dict_for_prompt(
                                        developer_context,
                                        max_chars=900,
                                    )
                                    if step_index == 0
                                    else ""
                                )
                                if developer_context_text:
                                    if workflow_input_context:
                                        workflow_input_context = (
                                            workflow_input_context
                                            + "\n\n"
                                            + developer_context_text
                                        )
                                    else:
                                        workflow_input_context = developer_context_text
                            except Exception as ce:
                                logger.debug("_build_agent_prompt: developer context render failed: %s", ce)
            except Exception as e:
                logger.debug("_build_agent_prompt: failed loading ticket metadata context: %s", e)

        # ── Inject run context (ticket/board/project context) from start_workflow_run(context=...) ──
        if run_id is not None:
            try:
                from distr.core.workflow.dispatcher import _runs_lock, _active_runs
                with _runs_lock:
                    run_ctx_obj = _active_runs.get(run_id)
                if run_ctx_obj:
                    # Legacy free-form context string — only use as fallback when no rich
                    # ticket context was already assembled from the DB (ticket_cli_context).
                    # Previously this overwrote the richer context, causing the agent to see
                    # only "Ticket: title\nDescription: ..." instead of the full structured data.
                    if (run_ctx_obj.context_prefix or "").strip() and not workflow_input_context:
                        workflow_input_context = run_ctx_obj.context_prefix.strip()
                    # Structured WorkflowRunContext — inject parent session data
                    if run_ctx_obj.run_ctx is not None:
                        structured = run_ctx_obj.run_ctx.as_context_string()
                        if structured:
                            if workflow_input_context:
                                workflow_input_context = (
                                    workflow_input_context + "\n\n" + structured
                                )
                            else:
                                workflow_input_context = structured
            except Exception as e:
                logger.debug("_build_agent_prompt: failed to load run context prefix: %s", e)

        # ── Build the compact handoff packet ──
        step_instruction = step_data["instruction"].strip()
        step_title = step_data.get("name", f"Step {step_index + 1}")
        step_description = step_data.get("description", "")
        from distr.core.workflow.ticket_contract import step_scope_overlay

        applicability = step_scope_overlay(step_title, workflow_input_context)
        if applicability:
            step_instruction = f"{step_instruction}\n\n[Ticket-specific applicability]\n{applicability}"
        step_config = step_data.get("config") or {}
        if isinstance(step_config, str):
            try:
                step_config = json.loads(step_config) or {}
            except Exception:
                step_config = {}
        guardrail_text = str(step_config.get("guardrail") or "").strip()
        from distr.core.work_intake.execution_policy import infer_step_role
        from distr.core.workflow.execution_mode import workflow_step_skills

        inferred_step_role = infer_step_role({**step_data, "config": step_config})
        active_step_skills = workflow_step_skills(
            inferred_step_role,
            list(step_config.get("skills") or []),
        )

        if bool(step_config.get("disable_tools")):
            tool_free_guardrail = (
                "[TOOL-FREE EXECUTION — HIGHEST PRIORITY]\n"
                "Do not read files, invoke tools, or emit tool-call markup. "
                "All context needed for this synthesis step is already supplied in this packet. "
                "Start directly with the named output fields and finish with the required status contract."
            )
            guardrail_text = "\n\n".join(
                item for item in (tool_free_guardrail, guardrail_text) if item
            )

        # Prepend step description if it exists (adds "why" context)
        if step_description:
            step_instruction = f"{step_description}\n\n{step_instruction}"
        if guardrail_text:
            # Guardrails are more important than explanatory prose when the
            # current-step section is compacted. Put them first so a cheaper
            # worker cannot lose the artifact/security boundaries in the
            # middle of a long instruction.
            step_instruction = f"[STEP GUARDRAILS]\n{guardrail_text}\n\n{step_instruction}"
        failure_checklist = step_config.get("failure_checklist")
        if failure_checklist:
            if isinstance(failure_checklist, list):
                checklist_text = "\n".join(
                    f"- {str(item).strip().lstrip('-').strip()}"
                    for item in failure_checklist
                    if str(item).strip()
                )
            else:
                checklist_text = str(failure_checklist).strip()
            if checklist_text:
                step_instruction = (
                    f"{step_instruction}\n\n[VALIDATION FAILURE CHECKLIST]\n{checklist_text}"
                )
        expected_outputs = [
            str(item).strip()
            for item in (step_config.get("expected_outputs") or [])
            if str(item).strip()
        ]
        if expected_outputs:
            required_names = ", ".join(expected_outputs)
            output_contract = "\n".join(
                f"- {item}: <concise value, artifact reference, or N/A with a ticket-specific reason>"
                for item in expected_outputs
            )
            step_instruction = (
                "[REQUIRED NAMED OUTPUTS - DO NOT OMIT]\n"
                f"{required_names}\n\n"
                f"{step_instruction}\n\n[EXPECTED OUTPUT CONTRACT]\n"
                "Return every named field below. Keep raw logs at their artifact source; pass only decisions, evidence and references.\n"
                f"{output_contract}"
            )
        tools = step_config.get("tools") if isinstance(step_config.get("tools"), list) else []
        other_tool = str(step_config.get("other_tool") or "").strip()
        if other_tool and "other" in [str(t).lower() for t in tools]:
            step_instruction = f"{step_instruction}\n\n[ADDITIONAL TOOL]\n{other_tool}"

        loop_context_summary = ""
        if run_id is not None:
            try:
                from distr.core.workflow.planning import build_loop_context_summary

                with _se().get_session() as db:
                    run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
                    run_data = json.loads(run.run_data or "{}") if run and run.run_data else {}
                    loop_contract = run_data.get("loop_contract") or {}
                    if not loop_contract and wf and getattr(wf, "workflow_input", None):
                        try:
                            loop_contract = json.loads(wf.workflow_input or "{}") or {}
                        except Exception:
                            loop_contract = {}
                    iteration = int(run_data.get("loop_iteration") or 0)
                    ticket_title = str(run_data.get("ticket_title") or "").strip()
                    if not ticket_title and getattr(run, "ticket_id", None):
                        try:
                            from distr.core.db.kanban import KanbanTicket

                            ticket_row = (
                                db.query(KanbanTicket)
                                .filter(KanbanTicket.id == int(run.ticket_id))
                                .first()
                            )
                            if ticket_row and ticket_row.title:
                                ticket_title = str(ticket_row.title).strip()
                        except Exception:
                            pass
                    loop_context_summary = build_loop_context_summary(
                        loop_contract,
                        iteration,
                        ticket_title=ticket_title,
                    )
            except Exception as e:
                logger.debug("_build_agent_prompt: loop context failed: %s", e)

        steering_context = ""
        if run_id is not None:
            try:
                from distr.core.workflow.steering_memory import build_steering_context_for_run_id

                steering_context = build_steering_context_for_run_id(run_id)
            except Exception as e:
                logger.debug("_build_agent_prompt: steering context failed: %s", e)

        execution_packet_context = self._build_workflow_execution_packet_context(
            step_data,
            run_id,
            workflow_id,
        )
        from distr.core.workflow.handoff_packet import (
            StepHandoffPacket,
            extract_required_handoff_fields,
            extract_source_urls,
            extract_ticket_contract,
            handoff_budget_for_role,
            select_relevant_memory,
        )
        from distr.core.workflow.step_iteration import HARNESS_REPORT_TEMPLATE

        objective_context = (
            f"Primary ticket and acceptance criteria:\n{workflow_input_context}\n\nWorkflow frame (secondary):\n{workflow_description}".strip()
            if workflow_input_context
            else (workflow_description or "Complete the requested workflow.")
        )
        constraints = [
            "Enabled workflow skills: " + ", ".join(active_step_skills) + ". Read and apply them when relevant. Use decisions-headroom for bulky supporting context, never for instructions or acceptance criteria.",
            loop_context_summary,
            "Stay on the linked ticket and current workflow step. Use project-local rules before generic assumptions. "
            "If required files or attachments are missing, report needs_input. Keep changes minimal, evidence-backed, and reversible.",
        ]
        try:
            from distr.core.workflow.blueprint_adherence import render_tool_bay_docs
            from distr.core.workflow.tools import normalize_tool_list

            tool_ids = normalize_tool_list(
                list(step_config.get("tools") or [])
                + list(step_config.get("ui_tools") or [])
            )
            if not tool_ids:
                tool_ids = ["cli", "playwright", "shell", "http"]
            constraints.insert(0, render_tool_bay_docs(tool_ids=tool_ids))
        except Exception:
            logger.debug("_build_agent_prompt: tool bay docs failed", exc_info=True)
        human_steering = "\n\n".join(
            item
            for item in (steering_context, continuation_input)
            if str(item or "").strip()
        )
        memory_candidates = [
            *list(execution_packet_context.get("memory_candidates") or []),
            context_rules,
            steering_context,
        ]
        memory_facts = select_relevant_memory(
            memory_candidates,
            query=f"{step_title}\n{step_instruction}\n{objective_context[:2200]}",
        )
        artifact_refs: list[str] = []
        prior_outcomes: list[dict[str, Any]] = []
        for item in prior_results:
            artifact_refs.extend(item.get("artifact_paths") or [])
            prior_outcomes.append({
                "title": item.get("title") or "Prior step",
                "status": item.get("status") or "completed",
                "summary": item.get("result") or "",
            })
        required_context_names = [
            str(item).strip()
            for item in (step_config.get("required_context") or [])
            if str(item).strip()
        ]
        required_context = "\n\n".join(
            fragment
            for fragment in (
                extract_required_handoff_fields(
                    item.get("raw_result") or item.get("result") or "",
                    required_context_names,
                )
                for item in reversed(prior_results)
            )
            if fragment
        )
        artifact_refs.extend(
            f"Ticket source URL: {url}"
            for url in extract_source_urls(objective_context)
        )
        packet = StepHandoffPacket(
            identity=dict(execution_packet_context.get("identity") or {
                "workflow_id": workflow_id,
                "run_id": run_id,
                "step_id": step_id,
                "step": step_title,
                "position": f"{step_index + 1}/{total_steps}",
            }),
            objective=objective_context,
            ticket_contract="\n\n".join(
                item
                for item in (
                    extract_ticket_contract(workflow_input_context),
                    applicability,
                )
                if str(item or "").strip()
            ),
            required_context=required_context,
            current_step={"title": step_title, "instruction": step_instruction},
            current_request=submitted_request,
            context_rules=context_rules,
            workflow_map=coordination_map,
            constraints=[item for item in constraints if str(item or "").strip()],
            prior_outcomes=prior_outcomes,
            artifact_refs=artifact_refs,
            memory_refs=list(execution_packet_context.get("memory_refs") or []),
            memory_facts=memory_facts,
            continuation=human_steering,
            return_contract=HARNESS_REPORT_TEMPLATE,
        )
        step_role = str(step_config.get("step_role") or "").strip().lower()
        prompt, telemetry = packet.render(max_chars=handoff_budget_for_role(step_role))
        telemetry["step_role"] = step_role or "unspecified"
        if telemetry.get("compacted") and run_id is not None:
            try:
                from distr.core.workflow.blueprint_adherence import (
                    compact_worker_context,
                    record_memory_compaction_note,
                )

                pumped = compact_worker_context(
                    role=step_role or "implementation",
                    objective=objective_context,
                    prior_text=prompt,
                    references=artifact_refs,
                    max_chars=handoff_budget_for_role(step_role),
                )
                note = str(
                    pumped.get("note")
                    or (
                        f"Compacted handoff for '{step_title}': "
                        f"{telemetry.get('raw_total_chars') or '?'} -> {len(prompt)} chars. "
                        "Inspect workspace memory and artifact pointers for full evidence."
                    )
                )
                telemetry["memory_pump"] = True
                with _se().get_session() as db:
                    run = db.query(AutoWorkflowRun).filter(
                        AutoWorkflowRun.id == int(run_id)
                    ).first()
                    if run:
                        try:
                            run_data = json.loads(run.run_data or "{}") or {}
                        except Exception:
                            run_data = {}
                        run_data = record_memory_compaction_note(run_data, note)
                        run.run_data = json.dumps(run_data, default=str)
                        db.commit()
                try:
                    from distr.core.workspace_memory.pickup_handoff import append_ledger, write_active

                    write_active("runs", int(run_id), note)
                    append_ledger(
                        "runs",
                        int(run_id),
                        event_type="memory_compaction",
                        message=note,
                        extra={
                            "step_id": step_id,
                            "pointers": list(pumped.get("references") or artifact_refs or [])[:8],
                        },
                    )
                except Exception:
                    logger.debug("_build_agent_prompt: workspace memory pump failed", exc_info=True)
            except Exception:
                logger.debug("_build_agent_prompt: memory pump failed", exc_info=True)
        self._record_context_telemetry(run_id, step_id, telemetry)

        logger.info(
            "_build_agent_prompt: step_id=%s run_id=%s prior_results=%d context_rules_len=%d workflow_input_len=%d feedback_len=%d packet_chars=%d",
            step_id,
            run_id,
            len(prior_results),
            len(context_rules or ""),
            len(workflow_input_context or ""),
            len(continuation_input or ""),
            len(prompt),
        )

        return prompt

    def _resolve_recording_name(self, step_data: Dict[str, Any], config: dict) -> Optional[str]:
        """Resolve the recording filename from config, step data, or linked action."""
        name = config.get("recording_name", "") or step_data.get("recording_filename", "")
        if name:
            return name
        action_id = config.get("recording_id") or step_data.get("action_id")
        if not action_id:
            return None
        if "approved_action" in step_data:
            action = step_data["approved_action"]
            return action["recording_filename"] if action and str(action["id"]) == str(action_id) else None
        try:
            from distr.core.db import Action
            with _se().get_session() as db:
                action = db.query(Action).filter(Action.id == action_id).first()
                if action and action.recording_filename:
                    return action.recording_filename
        except Exception as e:
            logger.warning("Could not load linked action %s: %s", action_id, e)
        return None

    def _get_run_context(self, step_id: int, run_id: Optional[int]):
        """Look up the active _RunContext for a workflow run, if any."""
        from distr.core.workflow.dispatcher import _runs_lock, _active_runs
        if run_id is not None:
            with _runs_lock:
                ctx = _active_runs.get(run_id)
            if ctx:
                logger.debug("_get_run_context: found run_id=%s in _active_runs", run_id)
                return ctx
            else:
                logger.warning("_get_run_context: run_id=%s not found in _active_runs (keys=%s)",
                               run_id, list(_active_runs.keys()))

        # Fallback: look up run from step's workflow
        with _se().get_session() as db:
            step = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == step_id).first()
            if step:
                run = db.query(AutoWorkflowRun).filter(
                    AutoWorkflowRun.workflow_id == step.workflow_id,
                    AutoWorkflowRun.current_step_id == step_id,
                    AutoWorkflowRun.status == "running",
                ).first()
                if run:
                    with _runs_lock:
                        return _active_runs.get(run.id)
        return None

    def _generate_code(self, instruction: str, action_type: str,
                        run_id: Optional[int] = None) -> Optional[str]:
        """Generate code from instruction using the coding LLM.

        If run_id is provided, includes workflow context (prior results,
        feedback, description) so the generated code is contextually aware.
        """
        try:
            from distr.core.workflow_engine.code_generator import CodeGeneratorService
            from distr.core.workflow_engine.step_types import StepType
            step_type = StepType.PLAYWRIGHT if action_type == "playwright" else StepType.EXECUTE_CODE

            # Build context string from workflow run history
            context = None
            if run_id is not None:
                context_parts = []
                try:
                    with _se().get_session() as db:
                        results = (
                            db.query(AutoWorkflowStepResult)
                            .filter(AutoWorkflowStepResult.run_id == run_id)
                            .order_by(AutoWorkflowStepResult.created_at)
                            .all()
                        )
                        for sr in results:
                            s = sr.step
                            title = s.name if s else f"Step {sr.step_id}"
                            result = (sr.agent_response or "").strip()
                            if result:
                                context_parts.append(f"{title}: {result[:500]}")

                        run = db.query(AutoWorkflowRun).filter(
                            AutoWorkflowRun.id == run_id).first()
                        if run and run.run_data:
                            run_data = json.loads(run.run_data or "{}")
                            feedback = run_data.get("feedback", "")
                            if feedback and feedback.strip():
                                context_parts.append(f"User feedback: {feedback.strip()[:500]}")
                except Exception as e:
                    logger.debug("_generate_code: failed to load context: %s", e)

                if context_parts:
                    context = "\n".join(context_parts)

            return CodeGeneratorService().generate_code(instruction, step_type, context=context)
        except Exception as e:
            logger.error("Code generation failed: %s", e)
            return None

    @staticmethod
    def _extract_attachment_paths(text: str) -> List[str]:
        if not text:
            return []
        # Capture absolute file paths that end in common media extensions.
        pattern = r"(/[^ \n\t\"']+\.(?:png|jpg|jpeg|webp|gif|mp4|mov|m4a|wav|mp3))"
        hits = re.findall(pattern, text, flags=re.IGNORECASE)
        deduped: List[str] = []
        for p in hits:
            if p not in deduped:
                deduped.append(p)
        return deduped

    def _augment_agent_result_with_tool_evidence(self, result_text: str, workflow_agent) -> str:
        """Append tool evidence + attachments so workflow history/audit is actionable."""
        base = (result_text or "").strip() or "Step completed."
        try:
            msgs = list(workflow_agent.messages or [])
        except Exception:
            return base

        # Collect tool outputs from this step only (messages since last user prompt).
        recent_tool_outputs: List[str] = []
        for msg in reversed(msgs):
            role = (msg or {}).get("role")
            if role == "user":
                break
            if role == "tool":
                content = str((msg or {}).get("content") or "").strip()
                if content:
                    recent_tool_outputs.append(content[:600])
        recent_tool_outputs.reverse()

        attachment_paths = self._extract_attachment_paths(base)
        for chunk in recent_tool_outputs:
            for path in self._extract_attachment_paths(chunk):
                if path not in attachment_paths:
                    attachment_paths.append(path)

        out = base
        if recent_tool_outputs:
            preview = "\n".join(f"- {c}" for c in recent_tool_outputs[:4])
            out = f"{out}\n\nTool evidence:\n{preview}"
        if attachment_paths:
            out = f"{out}\n\nAttachments:\n" + "\n".join(f"- {p}" for p in attachment_paths)
        return out[:8000]

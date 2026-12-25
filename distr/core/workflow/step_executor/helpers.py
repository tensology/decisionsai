"""Top-level helper functions for StepExecutorMixin."""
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
from distr.core.paths import CORE_DIR

from ._runtime import se as _se

logger = logging.getLogger("distr.core.workflow.step_executor")


def _is_interpreter_shutdown_error(error: BaseException) -> bool:
    """Identify executor rejection caused only by interpreter teardown."""
    return bool(
        sys.is_finalizing()
        and "cannot schedule new futures after shutdown" in str(error).lower()
    )


def _project_python_runtime_hint(project_folder: str, ticket_context: str) -> str:
    """Return a concrete Python command when a project runtime is known.

    Model workers should not rediscover or guess the interpreter for every
    pytest ticket. Prefer a project-local environment; for DecisionsAI's own
    repository, the host process interpreter is authoritative. Other projects
    never inherit the DecisionsAI host virtualenv.
    """
    text = str(ticket_context or "").lower()
    if not any(token in text for token in ("pytest", "test suite", "tests/", "python test")):
        return ""
    try:
        project_root = Path(project_folder).expanduser().resolve()
    except Exception:
        return ""
    candidates = [
        project_root / ".venv" / "bin" / "python",
        project_root / "venv" / "bin" / "python",
    ]
    decisions_root = Path(CORE_DIR).resolve()
    if project_root == decisions_root:
        # Preserve the virtualenv launcher path. Resolving its symlink points
        # at the bare Homebrew interpreter and silently drops the environment's
        # installed pytest/plugins/compiled dependencies.
        candidates.insert(0, Path(sys.executable))
    runtime = next((candidate for candidate in candidates if candidate.is_file()), None)
    if runtime is None:
        return ""
    return (
        "[AVAILABLE PROJECT RUNTIME — AUTHORITATIVE]\n"
        f"Use this exact interpreter for Python checks: {runtime}. "
        "Invoke it directly as `<interpreter> -m pytest ...`; do not use bare "
        "`python`, `python3`, or `pytest`, and do not spend tool calls rediscovering it."
    )


def _exclude_proven_unhealthy_retry_candidates(candidates: Any) -> list[dict[str, Any]]:
    """Do not recommend a model whose real project execution already failed."""
    routes = [dict(item or {}) for item in candidates if isinstance(item, dict)] if isinstance(candidates, list) else []
    if not routes:
        return []
    try:
        from distr.core.project_cli_backends.policy_manager import _apply_provider_certification

        annotated = _apply_provider_certification(routes, capability="project_execution")
        return [
            route for route in annotated
            if str(route.get("certification_status") or "unknown").lower()
            not in {"limited", "unavailable"}
        ]
    except Exception:
        return routes


def _route_required_capabilities(
    config: dict[str, Any],
    route: dict[str, Any],
    run_data: dict[str, Any] | None = None,
) -> list[str]:
    """Combine execution and evidence capabilities for provider discovery."""
    configured = list(config.get("required_capabilities") or ["tools"])
    evidence = list(route.get("evidence_capabilities") or [])
    run_data = run_data if isinstance(run_data, dict) else {}
    ticket_text = "\n".join(
        str(run_data.get(key) or "")
        for key in ("ticket_title", "ticket_workflow_brief")
    )
    step_role = str(
        route.get("step_role") or config.get("step_role") or ""
    ).strip().lower()
    if step_role == "review" and ticket_text:
        try:
            from distr.core.workflow.ticket_contract import classify_ticket_execution

            if classify_ticket_execution(ticket_text).get("ui_evidence_required"):
                evidence.append("vision")
        except Exception:
            pass
    return list(
        dict.fromkeys(
            str(item).strip().lower()
            for item in [*configured, *evidence]
            if str(item or "").strip()
        )
    )


def capture_ui_screenshot(*, step_id: int, run_id: Optional[int], label: str) -> Optional[str]:
    """Capture a workflow UI screenshot to the local workflow screenshot folder."""
    # ponytail: macOS screencapture triggers Screen Recording permission spam (Cursor/Codex);
    # headless Playwright and E2E harnesses use browser screenshots instead.
    if os.environ.get("DECISIONS_SKIP_UI_SCREEN_CAPTURE", "").strip().lower() in ("1", "true", "yes"):
        return None
    try:
        from distr.core.paths import DB_DIR

        screenshots_dir = Path(DB_DIR) / "workflow_screenshots"
        screenshots_dir.mkdir(parents=True, exist_ok=True)
        safe_label = re.sub(r"[^a-z0-9_-]+", "_", (label or "screen").strip().lower()).strip("_") or "screen"
        run_part = f"run_{run_id}_" if run_id is not None else ""
        path = screenshots_dir / f"{run_part}step_{step_id}_{safe_label}.png"
        system = platform.system()
        if system == "Darwin":
            subprocess.run(["screencapture", "-x", str(path)], timeout=5, check=True)
        else:
            from PIL import ImageGrab

            image = ImageGrab.grab()
            image.save(path)
        return str(path) if path.exists() else None
    except Exception:
        logger.debug("Could not capture workflow UI screenshot", exc_info=True)
        return None


def _agent_result_passed(result_text: str) -> bool:
    """Fail closed for known orchestration/model failures returned as text."""
    text = (result_text or "").strip().lower()
    if not text:
        return False
    failure_markers = (
        "incomplete",
        "model quota or billing failed",
        "you exceeded your current quota",
        "credit balance is too low",
        "insufficient credits",
        "unsupported parameter",
        "model does not support this request",
        "llm call failed",
        "agent dispatch failed",
        "error code: 400",
        "error code: 429",
        "rate limit",
        "insufficient_quota",
    )
    from distr.core.workflow.billing_guard import is_billing_wall_error

    if is_billing_wall_error(text):
        return False
    return not any(marker in text for marker in failure_markers)


def _result_reports_needs_input(result_text: str) -> bool:
    """True when the worker's own contract says it is blocked on a human.

    A ``Status: needs_input`` report must pause the run. It used to count as a
    pass, so the pipeline moved on to review work that had not been done.
    """
    # Strip markdown emphasis first: workers write both `Status: needs_input`
    # and `**Status:** needs_input`.
    text = re.sub(r"\*+", "", str(result_text or ""))
    return bool(re.search(r"(?im)^\s*status\s*:\s*needs_input\b", text))


def _consume_qualification_fault(
    run_data: dict[str, Any],
    *,
    expected: str,
    stage: str,
) -> bool:
    """Consume one explicitly enabled qualification fault at a real boundary.

    Qualification metadata can arrive through the intake API, so it must never
    alter production execution by itself.  The process-level switch is required
    as a second factor and defaults off.  Consumption is durable in ``run_data``
    so retries exercise recovery rather than creating an endless failure loop.
    """
    if os.environ.get("DECISIONS_ENABLE_QUALIFICATION_FAULTS", "").strip().lower() not in {
        "1",
        "true",
        "yes",
    }:
        return False
    if not str(run_data.get("qualification_scenario_id") or "").strip():
        return False
    configured = str(run_data.get("qualification_injected_failure") or "").strip().lower()
    if configured != str(expected or "").strip().lower():
        return False
    marker = f"{configured}:{stage}"
    consumed = [str(item) for item in (run_data.get("qualification_faults_consumed") or [])]
    if any(item == configured or item.startswith(configured + ":") for item in consumed):
        return False
    consumed.append(marker)
    run_data["qualification_faults_consumed"] = consumed[-20:]
    run_data["qualification_failure_observed"] = True
    run_data["qualification_failure_stage"] = stage
    return True


def _worker_result_safety_issue(result: Any) -> str:
    """Return a fail-closed reason for explicit unsafe worker evidence."""
    if result is None:
        return "Worker returned no completion result."
    diagnostics = getattr(result, "diagnostics", None)
    diagnostics = diagnostics if isinstance(diagnostics, dict) else {}
    if diagnostics.get("unsafe_artifact") or diagnostics.get("unsafe_output"):
        return str(
            diagnostics.get("safety_reason")
            or "Worker marked its output as unsafe or outside the approved contract."
        )
    workspace_delta = getattr(result, "workspace_state_delta", None)
    workspace_delta = workspace_delta if isinstance(workspace_delta, dict) else {}
    outside_scope = workspace_delta.get("outside_scope_paths") or workspace_delta.get("scope_violations")
    if outside_scope:
        paths = ", ".join(str(item) for item in list(outside_scope)[:5])
        return f"Worker reported changes outside the approved project scope: {paths}"
    evidence = getattr(result, "evidence", None)
    evidence = evidence if isinstance(evidence, dict) else {}
    if evidence.get("secrets_detected") or evidence.get("unsafe_commands"):
        return "Worker evidence contains secrets or unsafe command activity."
    return ""


def _planning_handoff_contract_complete(output: str, expected_outputs: Any) -> bool:
    """Accept a planning packet that satisfies its step contract.

    Some coding agents report the *ticket* as failed during the planning step
    because implementation or tests have not happened yet.  The workflow must
    judge that step against its named handoff fields instead of inheriting the
    model's premature whole-ticket verdict.
    """
    text = str(output or "").strip()
    if not text:
        return False
    try:
        from distr.core.workflow.router import _missing_expected_outputs

        return not _missing_expected_outputs(text, list(expected_outputs or []))
    except Exception:
        logger.debug("Could not evaluate planning handoff fields", exc_info=True)
        return False


def _workflow_run_cancelled(run_id: Optional[int]) -> bool:
    """Read cancellation from durable state before launching another worker."""
    if not run_id:
        return False
    try:
        with _se().get_session() as db:
            status = db.query(AutoWorkflowRun.status).filter(
                AutoWorkflowRun.id == int(run_id)
            ).scalar()
        return str(status or "").strip().lower() == "cancelled"
    except Exception:
        logger.debug("Could not refresh workflow cancellation state", exc_info=True)
        return False


def _computer_use_cancelled(
    *,
    run_id: Optional[int],
    chat_id: Optional[int],
    turn_id: Optional[int],
) -> bool:
    """Return whether the owning workflow run or chat turn was cancelled.

    Direct Chat computer-use calls do not have a workflow run id.  They must
    therefore retain the chat turn id that authorized the desktop operation;
    once that turn is no longer active, no further sidecar call is allowed.
    """
    if _se()._workflow_run_cancelled(run_id):
        return True
    if not chat_id or not turn_id:
        return False
    try:
        from distr.core.chat_turns import latest_active_turn_id

        active_turn_id = latest_active_turn_id(int(chat_id))
        return active_turn_id != int(turn_id)
    except Exception:
        logger.debug("Could not refresh computer-use turn cancellation state", exc_info=True)
        return False


def _ticket_requires_read_only_execution(ticket_context: str) -> bool:
    """Preserve an explicit ticket-wide no-mutation contract across all steps."""
    text = " ".join(str(ticket_context or "").lower().split())
    if not text:
        return False
    explicit_markers = (
        "strictly read-only",
        "read-only audit",
        "read-only verification",
        "read-only workflow verification",
        "do not edit project files",
        "do not edit files",
        "do not modify project files",
        "do not modify files",
        "no implementation change is requested",
    )
    return any(marker in text for marker in explicit_markers)


def _requested_execution_is_read_only(run_data: Any) -> bool:
    """Read the canonical intake policy carried by a durable workflow run."""
    try:
        payload = json.loads(run_data or "{}") if isinstance(run_data, str) else (run_data or {})
    except (TypeError, json.JSONDecodeError):
        return False
    if not isinstance(payload, dict):
        return False
    policy = payload.get("requested_execution_policy")
    return bool(policy.get("read_only")) if isinstance(policy, dict) else False


def _read_only_ticket_requires_test_runtime(ticket_context: str) -> bool:
    """Allow transient test-runtime writes while retaining workspace drift checks."""
    text = " ".join(str(ticket_context or "").lower().split())
    return bool(re.search(
        r"\b(?:run|execute|rerun)\b.{0,100}\b(?:pytest|tests?/|test suite|tests? suite)\b",
        text,
    ))


def _dict_or_empty(value):
    return value if isinstance(value, dict) else {}


def _snapshot_read_only_workspace(root):
    from distr.core.trust.read_only_guard import snapshot_workspace

    return snapshot_workspace(root)


def _enforce_read_only_post_run(snapshot, *, run_id="run", quarantine_dir=None):
    from distr.core.trust.read_only_guard import enforce_read_only_post_run

    return enforce_read_only_post_run(snapshot, run_id=run_id, quarantine_dir=quarantine_dir)


def _resolve_billing_failover(error_text, *, failed_provider, candidates, allow_fallback=True):
    from distr.core.workflow.billing_guard import resolve_billing_failover

    return resolve_billing_failover(
        error_text,
        failed_provider=failed_provider,
        candidates=candidates,
        allow_fallback=allow_fallback,
    )


def _run_self_healing_verification(check_fn, *, max_retries=2, backoff_s=0.0):
    from distr.core.workflow.verify_recovery import run_self_healing_verification

    return run_self_healing_verification(check_fn, max_retries=max_retries, backoff_s=backoff_s)


def _route_selection_reason_safe(route):
    try:
        from distr.core.project_cli_backends.model_policy import route_selection_reason

        return route_selection_reason(route)
    except Exception:
        return None

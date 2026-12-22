"""Machine-verifiable CompletionProof and risk-calibrated reply policy.

Replaces prose-parsed completion guesswork with a deterministic proof bundle
computed from workflow step results, validation records, ChatTurnEvent tool/test
telemetry, and optional repository cleanliness checks.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
import logging
import os
import subprocess
from typing import Any, Iterable

logger = logging.getLogger(__name__)

_PASS_STEP_STATUSES = frozenset({"passed", "completed", "skipped"})
_FAIL_VALIDATION_STATUSES = frozenset({"failed", "error", "blocked", "rejected"})
_NO_BLOCKER_TOKENS = frozenset({"", "none", "n/a", "na", "nil", "no", "no blockers", "none."})
_BLOCKING_WORKER_STATUSES = frozenset({"blocked", "needs_input", "needs-input", "failed", "error", "partial"})


@dataclass
class CompletionProof:
    """Structured proof bundle evaluated before autonomous customer messaging."""

    schema_version: int = 1
    run_id: int | None = None
    ticket_id: int | None = None
    chat_id: int | None = None
    turn_id: int | None = None
    hindrance_score: int = 0
    hindrances: list[dict[str, str]] = field(default_factory=list)
    checks: dict[str, Any] = field(default_factory=dict)
    ready_for_autonomous_reply: bool = True
    primary_blocker: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _parse_iso_timestamp(value: Any) -> float | None:
    if not value:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _check_git_clean(project_folder: str | None) -> bool | None:
    """Return False if unmerged conflict markers exist in git status, True if clean/normal, None if unavailable."""
    folder = str(project_folder or "").strip()
    if not folder or not os.path.isdir(folder):
        return None
    try:
        completed = subprocess.run(
            ["git", "-C", folder, "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception:
        return None
    if completed.returncode != 0:
        return None
    conflict_prefixes = ("UU", "AA", "DD", "AU", "UA", "DU", "UD")
    for line in completed.stdout.splitlines():
        if len(line) >= 2 and line[:2] in conflict_prefixes:
            return False
    return True


def _extract_worker_blockers(step_outputs: Iterable[str]) -> list[str]:
    try:
        from distr.core.workflow.step_iteration import parse_harness_step_report
    except Exception:
        return []

    blockers: list[str] = []
    for raw in step_outputs:
        text = str(raw or "").strip()
        if not text:
            continue
        parsed = parse_harness_step_report(text) or {}
        worker_status = str(parsed.get("status") or "").strip().lower().replace("-", "_")
        blocker_text = str(parsed.get("blockers") or "").strip()
        if blocker_text.lower() not in _NO_BLOCKER_TOKENS:
            if blocker_text not in blockers:
                blockers.append(blocker_text[:240])
        elif worker_status in _BLOCKING_WORKER_STATUSES:
            note = f"worker reported status '{worker_status}'"
            if note not in blockers:
                blockers.append(note)
    return blockers


def _evaluate_tests_verified(turn_evidence: dict[str, Any] | None) -> tuple[bool | None, str]:
    """Check whether the latest test in turn_evidence passed and ran after the latest file edit."""
    if not isinstance(turn_evidence, dict):
        return None, ""
    last_test = turn_evidence.get("last_test")
    if not isinstance(last_test, dict):
        return None, ""
    exit_code = last_test.get("exit_code")
    status = str(last_test.get("status") or "").strip().lower()
    test_passed = (exit_code == 0) if exit_code is not None else status in {"completed", "passed", "success", "ok"}
    if not test_passed:
        name = str(last_test.get("name") or "test suite")
        return False, f"last test run ({name}) failed"

    last_file = turn_evidence.get("last_file")
    if isinstance(last_file, dict) and last_file.get("mtime_ns") and last_test.get("timestamp"):
        test_ts = _parse_iso_timestamp(last_test.get("timestamp"))
        file_ts = float(last_file["mtime_ns"]) / 1_000_000_000.0
        if test_ts is not None and file_ts > test_ts + 1.0:
            path = str(last_file.get("path") or "a file")
            return False, f"{path} was modified after the last passing test"
    return True, ""


def build_completion_proof(
    *,
    run_status: str,
    steps: Iterable[dict[str, Any]] = (),
    validation_records: Iterable[dict[str, Any]] = (),
    turn_evidence: dict[str, Any] | None = None,
    tool_failures: int = 0,
    terminal_warning: str = "",
    project_folder: str | None = None,
    run_id: int | None = None,
    ticket_id: int | None = None,
    chat_id: int | None = None,
    turn_id: int | None = None,
) -> CompletionProof:
    """Build a deterministic CompletionProof and hindrance_score from observed run facts."""
    hindrances: list[dict[str, str]] = []
    score = 0

    def add_hindrance(code: str, points: int, summary: str, *, severity: str = "blocker") -> None:
        nonlocal score
        score += points
        hindrances.append({"code": code, "severity": severity, "summary": summary})

    normalized_status = str(run_status or "").strip().lower()
    if normalized_status != "completed":
        add_hindrance(
            "run_not_completed",
            100,
            f"workflow run ended with status '{normalized_status or 'unknown'}'",
        )

    step_list = list(steps or ())
    passed_steps = [
        step for step in step_list
        if str(step.get("status") or "").strip().lower() in _PASS_STEP_STATUSES
    ]
    failed_steps = [
        str(step.get("title") or step.get("name") or "step")
        for step in step_list
        if str(step.get("status") or "").strip().lower() not in _PASS_STEP_STATUSES
    ]
    steps_passed = len(failed_steps) == 0
    if failed_steps and (normalized_status != "completed" or not passed_steps):
        add_hindrance(
            "step_not_passed",
            50 * len(failed_steps),
            f"step did not pass: {', '.join(failed_steps[:3])}",
        )

    validation_list = list(validation_records or ())
    failed_validations = [
        str(rec.get("summary") or rec.get("check_type") or rec.get("status") or "validation")
        for rec in validation_list
        if str(rec.get("status") or "").strip().lower() in _FAIL_VALIDATION_STATUSES
        or rec.get("passed") is False
    ]
    validation_passed = len(failed_validations) == 0
    if failed_validations:
        add_hindrance(
            "validation_failed",
            40 * len(failed_validations),
            f"validation failed: {failed_validations[0][:160]}",
        )

    tests_verified, test_issue = _evaluate_tests_verified(turn_evidence)
    if tests_verified is False:
        add_hindrance("tests_unverified", 35, test_issue)

    blocker_source_steps = passed_steps if passed_steps else step_list
    worker_blockers = _extract_worker_blockers(
        step.get("agent_response") or step.get("raw_output") or "" for step in blocker_source_steps
    )
    if worker_blockers:
        add_hindrance("worker_blocker", 30, f"worker reported blocker: {worker_blockers[0]}")

    warning_text = str(terminal_warning or "").strip()
    if warning_text:
        add_hindrance("terminal_warning", 25, f"run warning: {warning_text[:160]}")

    unrecovered_tool_failures = max(0, int(tool_failures or 0))
    if unrecovered_tool_failures > 0 and tests_verified is not True:
        add_hindrance(
            "tool_failures",
            20 * unrecovered_tool_failures,
            f"{unrecovered_tool_failures} tool call(s) failed without a subsequent passing test",
        )

    diff_clean = _check_git_clean(project_folder)
    if diff_clean is False:
        add_hindrance("git_conflicts", 15, "repository has unresolved git merge conflicts")

    primary_blocker = hindrances[0]["summary"] if hindrances else ""
    checks = {
        "steps_passed": steps_passed,
        "validation_passed": validation_passed,
        "tests_verified": tests_verified,
        "tool_failures": unrecovered_tool_failures,
        "terminal_warning": warning_text,
        "worker_blockers": worker_blockers,
        "diff_clean": diff_clean,
    }
    return CompletionProof(
        run_id=run_id,
        ticket_id=ticket_id,
        chat_id=chat_id,
        turn_id=turn_id,
        hindrance_score=score,
        hindrances=hindrances,
        checks=checks,
        ready_for_autonomous_reply=(score == 0),
        primary_blocker=primary_blocker,
    )


def collect_run_completion_proof(
    db,
    *,
    run_id: int | None,
    ticket_id: int | None,
    chat_id: int | None,
    turn_id: int | None,
    run_status: str,
    step_results: Iterable[Any] = (),
    validation_records: Iterable[dict[str, Any]] = (),
    terminal_warning: str = "",
    project_folder: str | None = None,
) -> CompletionProof:
    """Gather turn telemetry from the database and build a CompletionProof."""
    evidence: dict[str, Any] | None = None
    tool_failures = 0
    if db is not None and chat_id is not None and turn_id is not None:
        try:
            from distr.core.db import ChatTurnEvent
            from distr.core.workflow.thread_lifecycle import turn_evidence

            evidence = turn_evidence(db, int(chat_id), int(turn_id))
            tool_failures = int(
                db.query(ChatTurnEvent)
                .filter_by(chat_id=int(chat_id), turn_id=int(turn_id), event_type="tool_failed")
                .count()
            )
        except Exception:
            logger.debug("Could not collect turn telemetry for run %s", run_id, exc_info=True)

    steps: list[dict[str, Any]] = []
    for sr in step_results:
        if isinstance(sr, dict):
            steps.append(sr)
        else:
            step_obj = getattr(sr, "step", None)
            steps.append({
                "title": getattr(step_obj, "name", None) or f"Step {getattr(sr, 'step_id', '?')}",
                "status": getattr(sr, "status", ""),
                "agent_response": getattr(sr, "agent_response", "") or "",
            })

    return build_completion_proof(
        run_status=run_status,
        steps=steps,
        validation_records=validation_records,
        turn_evidence=evidence,
        tool_failures=tool_failures,
        terminal_warning=terminal_warning,
        project_folder=project_folder,
        run_id=run_id,
        ticket_id=ticket_id,
        chat_id=chat_id,
        turn_id=turn_id,
    )


def evaluate_reply_policy(
    *,
    completion_proof: CompletionProof | dict[str, Any] | None,
    class_key: str,
    promises: list[str],
    shaped: str,
    ask_first: bool,
    ask_reason: str,
    approval_char_threshold: int = 400,
    gated_classes: frozenset[str] = frozenset({"heavy", "critical"}),
) -> dict[str, Any]:
    """Decide whether a closing reply should auto-send, enter veto countdown, or gate.

    When ``completion_proof`` is None, preserves the legacy static gating rules
    so direct callers without proof telemetry behave identically.
    """
    legacy_bits: list[str] = []
    if promises:
        legacy_bits.append(f"it claims work is live ({promises[0]})")
    if len(shaped) > approval_char_threshold:
        legacy_bits.append("it is a long reply")
    if class_key in gated_classes:
        legacy_bits.append(f"the ticket is {class_key}")
    legacy_reason = " and ".join(legacy_bits)

    if completion_proof is None:
        reason = " and ".join(bit for bit in (ask_reason if ask_first else "", legacy_reason) if bit)
        return {
            "action": "gate" if reason else "auto_send",
            "reason": reason,
            "blast_radius": "high" if class_key in gated_classes else "standard",
        }

    proof = completion_proof.to_dict() if isinstance(completion_proof, CompletionProof) else dict(completion_proof)
    hindrance_score = int(proof.get("hindrance_score") or 0)
    primary_blocker = str(proof.get("primary_blocker") or "").strip()

    if ask_first:
        reason = ask_reason or "you asked to approve messages to clients first"
        if hindrance_score > 0 and primary_blocker:
            reason = f"{reason} and {primary_blocker}"
        return {"action": "gate", "reason": reason, "blast_radius": "ask_first"}

    if hindrance_score > 0:
        reason = primary_blocker or f"completion proof reported hindrances (score={hindrance_score})"
        return {"action": "gate", "reason": reason, "blast_radius": "blocked"}

    if class_key in gated_classes:
        return {
            "action": "gate",
            "reason": f"the ticket is {class_key}",
            "blast_radius": "high",
        }

    if promises or len(shaped) > approval_char_threshold:
        return {
            "action": "veto_countdown",
            "reason": legacy_reason,
            "blast_radius": "medium",
        }

    return {"action": "auto_send", "reason": "", "blast_radius": "low"}

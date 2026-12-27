"""Durable, secret-redacted handoff checkpoints for incomplete worker runs.

When a worker stops early (round_limit, stale, wedged_tool, billing 402, or
gate block), this module builds a compact, bounded checkpoint so the next retry
resumes with structured context instead of starting cold and burning rounds on
redundant repository discovery.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

from distr.core.secret_redaction import redact_stop_report

_MAX_FILES = 30
_MAX_CHECKS = 20
_MAX_SUMMARY_CHARS = 1200
_MAX_ERROR_CHARS = 400
_MAX_JSON_BYTES = 8192


def _dedupe_bounded(items: Iterable[Any], limit: int, *, item_max_chars: int = 180) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in items:
        text = re.sub(r"\s+", " ", str(raw or "").strip())
        if not text:
            continue
        if len(text) > item_max_chars:
            text = text[: item_max_chars - 1].rstrip() + "..."
        if text not in seen:
            seen.add(text)
            out.append(text)
            if len(out) >= limit:
                break
    return out


def _infer_next_step_hint(status: str, error: str) -> str:
    low = f"{status} {error}".lower()
    if "round_limit" in low:
        return (
            "Previous attempt hit the tool-round ceiling. Do not repeat broad repo discovery; "
            "continue directly from the files and partial findings below, apply the fix, run focused checks, and finish."
        )
    if "402" in low or "credit" in low or "billing" in low or "quota" in low:
        return (
            "Previous attempt stopped at a provider billing/credit limit. "
            "Continue directly from the recorded state below without re-discovering the repository."
        )
    if "stale" in low or "wedged" in low or "timeout" in low:
        return (
            "Previous attempt stalled on a tool or timer. Avoid repeating the stalled command unchanged; "
            "use a narrower command or inspect the recorded files directly."
        )
    return (
        "Previous attempt did not complete. Continue from the recorded files, checks, and partial summary below "
        "rather than restarting discovery from zero."
    )


def build_incomplete_checkpoint(
    *,
    status: str,
    error: str = "",
    output_text: str = "",
    files_changed: Iterable[str] | None = None,
    verification: dict[str, Any] | None = None,
    stop_report: dict[str, Any] | None = None,
    prior_checkpoint: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a bounded, redacted handoff checkpoint, accumulating prior attempts."""
    prior = prior_checkpoint if isinstance(prior_checkpoint, dict) else {}
    prior_files = prior.get("files_touched") if isinstance(prior.get("files_touched"), list) else []
    prior_checks = prior.get("checks_passed") if isinstance(prior.get("checks_passed"), list) else []

    current_checks: list[str] = []
    if isinstance(verification, dict):
        for entry in verification.get("checks") or []:
            if isinstance(entry, dict) and str(entry.get("status") or "").lower() == "passed":
                name = str(entry.get("check") or "").strip()
                if name:
                    current_checks.append(name)

    stop = stop_report if isinstance(stop_report, dict) else {}
    round_count = stop.get("round_count") if isinstance(stop.get("round_count"), dict) else {}
    last_tool = stop.get("last_tool") if isinstance(stop.get("last_tool"), dict) else None
    last_file = stop.get("last_file") if isinstance(stop.get("last_file"), dict) else None

    extra_files: list[str] = list(files_changed or [])
    if last_file and last_file.get("path"):
        extra_files.append(str(last_file["path"]))

    clean_error = re.sub(r"\s+", " ", str(error or "").strip())[:_MAX_ERROR_CHARS]
    clean_output = str(output_text or "").strip()
    if len(clean_output) > _MAX_SUMMARY_CHARS:
        clean_output = clean_output[-_MAX_SUMMARY_CHARS:]
    if not clean_output and isinstance(prior.get("partial_summary"), str):
        clean_output = prior["partial_summary"][-_MAX_SUMMARY_CHARS:]

    attempt_count = max(1, int(prior.get("attempt_count") or 0) + 1)
    checkpoint: dict[str, Any] = {
        "schema_version": 1,
        "attempt_count": attempt_count,
        "status": str(status or "failed").strip() or "failed",
        "reason": str(stop.get("run_status") or status or "failed").strip(),
        "error": clean_error,
        "rounds_used": int(round_count.get("used") or 0) if round_count else None,
        "rounds_max": int(round_count.get("max") or 0) if round_count else None,
        "files_touched": _dedupe_bounded([*prior_files, *extra_files], _MAX_FILES),
        "checks_passed": _dedupe_bounded([*prior_checks, *current_checks], _MAX_CHECKS),
        "last_tool": str(last_tool.get("name") or "") if last_tool else "",
        "partial_summary": clean_output,
        "next_step_hint": _infer_next_step_hint(str(status or ""), clean_error),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }

    redacted = redact_stop_report(checkpoint)
    encoded = json.dumps(redacted, ensure_ascii=False)
    if len(encoded.encode("utf-8")) > _MAX_JSON_BYTES:
        redacted["partial_summary"] = str(redacted.get("partial_summary") or "")[-400:]
        redacted["files_touched"] = list(redacted.get("files_touched") or [])[:12]
        redacted["checks_passed"] = list(redacted.get("checks_passed") or [])[:10]
    return redacted


def format_checkpoint_resume_prompt(checkpoint: dict[str, Any] | None) -> str:
    """Format a compact resume preamble for the next retry attempt."""
    if not isinstance(checkpoint, dict) or not checkpoint:
        return ""
    lines = [
        "[PRIOR ATTEMPT CHECKPOINT - RESUME FROM HERE]",
        f"Previous attempts: {checkpoint.get('attempt_count', 1)} | Last stop: {checkpoint.get('reason') or checkpoint.get('status') or 'incomplete'}",
    ]
    if checkpoint.get("rounds_used") and checkpoint.get("rounds_max"):
        lines.append(f"Rounds used on last attempt: {checkpoint['rounds_used']}/{checkpoint['rounds_max']}")
    if checkpoint.get("error"):
        lines.append(f"Last error: {checkpoint['error']}")
    files = checkpoint.get("files_touched") or []
    if files:
        lines.append("Files already touched/observed: " + ", ".join(str(f) for f in files[:15]))
    checks = checkpoint.get("checks_passed") or []
    if checks:
        lines.append("Checks already passed: " + "; ".join(str(c) for c in checks[:10]))
    summary = str(checkpoint.get("partial_summary") or "").strip()
    if summary:
        lines.append("Prior partial findings:\n" + summary[:900])
    hint = str(checkpoint.get("next_step_hint") or "").strip()
    if hint:
        lines.append("Directive: " + hint)
    return "\n".join(lines)


def load_latest_thread_checkpoint(
    *,
    ticket_id: int | None = None,
    session_provider: Callable | None = None,
) -> dict[str, Any] | None:
    """Return the latest incomplete handoff checkpoint for ``ticket_id``, or None if completed/absent."""
    if not ticket_id:
        return None
    if session_provider is None:
        from distr.core.db import get_session as session_provider
    from distr.core.db.kanban import ProjectExecutionSession

    try:
        with session_provider() as db:
            row = (
                db.query(ProjectExecutionSession)
                .filter(ProjectExecutionSession.ticket_id == int(ticket_id))
                .order_by(ProjectExecutionSession.id.desc())
                .first()
            )
            if row is None:
                return None
            if str(row.status or "").strip().lower() == "completed":
                return None
            raw_packet = getattr(row, "output_packet", None)
            packet = json.loads(raw_packet) if isinstance(raw_packet, str) and raw_packet.strip() else (
                raw_packet if isinstance(raw_packet, dict) else {}
            )
            if not isinstance(packet, dict):
                return None
            checkpoint = packet.get("handoff_checkpoint")
            return checkpoint if isinstance(checkpoint, dict) else None
    except Exception:
        return None

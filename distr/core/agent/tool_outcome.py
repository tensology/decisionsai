"""Uniform delivery-receipt / outcome contract for tool results.

A tool returning from ``_run`` is not proof that the side effect happened.
Callers used to record ``completed`` whenever no exception was raised, even
when the result text was an error, a queued hand-off, or a partial batch.

This module classifies the model-visible result into a truthful status and
extracts whatever receipt evidence is present (event ids, created vs requested
counts, message ids). ``completed`` requires that evidence for side-effecting
tools that advertise it.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Optional

STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_PARTIAL = "partial"
STATUS_QUEUED = "queued"
STATUS_WAITING = "waiting_for_user"
STATUS_CANCELLED = "cancelled"
STATUS_TIMED_OUT = "timed_out"

_TERMINAL_FAILURES = frozenset(
    {STATUS_FAILED, "error", STATUS_CANCELLED, "canceled", STATUS_TIMED_OUT}
)
_NON_SUCCESS = frozenset(
    {
        STATUS_FAILED,
        "error",
        STATUS_CANCELLED,
        "canceled",
        STATUS_PARTIAL,
        STATUS_QUEUED,
        STATUS_TIMED_OUT,
    }
)

# Side-effecting tools whose success text historically claimed delivery
# before the remote system confirmed it.
_QUEUED_DELIVERY_TOOLS = frozenset(
    {
        "send_file_to_telegram",
        "send_message_to_telegram",
        "send_to_telegram",
        "send_voice_note_to_telegram",
    }
)

_ERROR_PREFIXES = (
    "error:",
    "error ",
    "error executing",
    "error building",
    "error sending",
    "error generating",
    "error queueing",
    "failed:",
    "failed ",
    "traceback",
    "unsupported ",
    "unknown action",
    "missing required",
    "could not ",
    "unable to ",
    "tensology error",
    "blocked ",
    "skipped by ",
)

_HTTP_FAILURE_RE = re.compile(
    r"\b(?:http\s*)?(?:status\s*)?(?:401|403|404|409|429|500|502|503)\b",
    re.IGNORECASE,
)
_TIMEOUT_RE = re.compile(r"\b(?:timed?\s*out|timeout)\b", re.IGNORECASE)
_BATCH_COUNTS_RE = re.compile(
    r"(?:created|updated|deleted|sent)\s+(\d+)\s+(?:event\(s\)|item\(s\)|file\(s\)|message\(s\))?"
    r".{0,40}?(?:failed\s+(\d+))?"
    r".{0,40}?(?:input(?:\s+rows|\s+ids)?|requested)\s+(\d+)",
    re.IGNORECASE | re.DOTALL,
)
_CREATED_OF_RE = re.compile(
    r"(?:created|updated|deleted)\s+(\d+)\s+of\s+(\d+)",
    re.IGNORECASE,
)
_EVENT_ID_RE = re.compile(r"\b(?:id|event_id|message_id|file_id)\s*[:=]\s*([A-Za-z0-9_.:-]+)", re.IGNORECASE)
_MESSAGE_ID_JSON_KEYS = ("id", "message_id", "file_id", "event_id")
_STAGE_RECEIPT_RE = re.compile(
    r"STAGE_RECEIPT\s+staged=(true|false)\s+keys=([^\s]*)\s+ticket_ids=([^\s]*)\s+count=(\d+)",
    re.IGNORECASE,
)
_STRUCTURED_SEND_RE = re.compile(
    r"(?i)\b(?:file sent|voice note sent|message sent)\b.*\bmessage_id=([A-Za-z0-9_.:-]+)"
)

_QUEUED_TEXT_RE = re.compile(
    r"(?i)\b(?:"
    r"found and sending|"
    r"queued for telegram|"
    r"sending (?:file|message)"
    r")\b"
)


@dataclass
class ToolOutcome:
    """Truthful terminal outcome for one tool invocation."""

    status: str
    tool_name: str = ""
    result: str = ""
    requested: Optional[int] = None
    succeeded: Optional[int] = None
    failed: Optional[int] = None
    evidence: dict[str, Any] = field(default_factory=dict)
    reason: str = ""

    @property
    def is_success(self) -> bool:
        return self.status == STATUS_COMPLETED

    @property
    def has_receipt(self) -> bool:
        if self.evidence.get("ids"):
            return True
        if self.succeeded is not None and self.requested is not None:
            return self.succeeded == self.requested and self.requested > 0
        return self.status == STATUS_COMPLETED and not _QUEUED_TEXT_RE.search(self.result or "")


def looks_like_error(result: Optional[str]) -> bool:
    """Return True when the result text is an error, refusal, or HTTP failure."""
    text = str(result or "").strip()
    if not text:
        return False
    lowered = text.lower()
    if lowered.startswith(_ERROR_PREFIXES) or lowered.rstrip(":") in {
        prefix.strip().rstrip(":") for prefix in _ERROR_PREFIXES
    }:
        return True
    if _TIMEOUT_RE.search(lowered) and (
        lowered.startswith("error") or "tool '" in lowered or "timed out after" in lowered
    ):
        return True
    if _HTTP_FAILURE_RE.search(text) and (
        "unauthorized" in lowered
        or "forbidden" in lowered
        or re.search(r"\b(?:http|status|code)\b", lowered)
    ):
        return True
    try:
        payload = json.loads(text)
    except (TypeError, ValueError, json.JSONDecodeError):
        payload = None
    if isinstance(payload, dict):
        status = str(payload.get("status") or "").lower()
        if payload.get("success") is False or payload.get("ok") is False:
            return True
        if payload.get("error"):
            return True
        if status in {"error", "failed", "failure"}:
            return True
    return False


def parse_batch_counts(result: str) -> tuple[Optional[int], Optional[int], Optional[int]]:
    """Return ``(succeeded, failed, requested)`` parsed from a batch summary."""
    text = str(result or "")
    match = _CREATED_OF_RE.search(text)
    if match:
        succeeded = int(match.group(1))
        requested = int(match.group(2))
        failed = max(0, requested - succeeded)
        return succeeded, failed, requested
    match = _BATCH_COUNTS_RE.search(text)
    if match:
        succeeded = int(match.group(1))
        failed = int(match.group(2) or 0)
        requested = int(match.group(3))
        return succeeded, failed, requested
    return None, None, None


def extract_receipt_ids(result: str) -> list[str]:
    """Collect confirmation ids advertised in a tool result."""
    text = str(result or "")
    ids = [m.group(1) for m in _EVENT_ID_RE.finditer(text)]
    structured_send = _STRUCTURED_SEND_RE.search(text)
    if structured_send:
        ids.append(structured_send.group(1))
    stage = _STAGE_RECEIPT_RE.search(text)
    if stage and stage.group(1).lower() == "true":
        ids.extend([part for part in (stage.group(2) or "").split(",") if part])
        ids.extend([part for part in (stage.group(3) or "").split(",") if part])
    try:
        payload = json.loads(text)
    except (TypeError, ValueError, json.JSONDecodeError):
        payload = None
    if isinstance(payload, dict):
        for key in _MESSAGE_ID_JSON_KEYS:
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                ids.append(value.strip())
    # Preserve order, drop duplicates.
    seen: set[str] = set()
    unique: list[str] = []
    for item in ids:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return unique


def classify_tool_outcome(
    result: Optional[str],
    *,
    tool_name: str = "",
    requested_status: str = STATUS_COMPLETED,
) -> ToolOutcome:
    """Classify a tool result into a truthful status with receipt evidence."""
    requested_status = (requested_status or STATUS_COMPLETED).strip().lower()
    text = str(result or "")
    name = str(tool_name or "").strip()
    succeeded, failed, requested = parse_batch_counts(text)
    ids = extract_receipt_ids(text)
    evidence: dict[str, Any] = {}
    if ids:
        evidence["ids"] = ids
    if requested is not None:
        evidence["requested"] = requested
        evidence["succeeded"] = succeeded
        evidence["failed"] = failed

    if requested_status in {"cancelled", "canceled"}:
        return ToolOutcome(
            status=STATUS_CANCELLED,
            tool_name=name,
            result=text,
            requested=requested,
            succeeded=succeeded,
            failed=failed,
            evidence=evidence,
            reason="cancelled",
        )
    if requested_status in _TERMINAL_FAILURES:
        status = STATUS_TIMED_OUT if requested_status == STATUS_TIMED_OUT else STATUS_FAILED
        return ToolOutcome(
            status=status,
            tool_name=name,
            result=text,
            requested=requested,
            succeeded=succeeded,
            failed=failed,
            evidence=evidence,
            reason=requested_status,
        )

    lowered = text.strip().lower()
    if lowered.startswith("approval required") or "[action required" in lowered:
        return ToolOutcome(
            status=STATUS_WAITING,
            tool_name=name,
            result=text,
            evidence=evidence,
            reason="waiting_for_user",
        )
    if looks_like_error(text):
        status = STATUS_TIMED_OUT if _TIMEOUT_RE.search(lowered) else STATUS_FAILED
        return ToolOutcome(
            status=status,
            tool_name=name,
            result=text,
            requested=requested,
            succeeded=succeeded,
            failed=failed,
            evidence=evidence,
            reason="error_result",
        )

    if requested is not None and succeeded is not None and succeeded < requested:
        return ToolOutcome(
            status=STATUS_PARTIAL,
            tool_name=name,
            result=text,
            requested=requested,
            succeeded=succeeded,
            failed=failed if failed is not None else requested - succeeded,
            evidence=evidence,
            reason="partial_batch",
        )
    if "partial:" in lowered:
        return ToolOutcome(
            status=STATUS_PARTIAL,
            tool_name=name,
            result=text,
            requested=requested,
            succeeded=succeeded,
            failed=failed,
            evidence=evidence,
            reason="partial_marker",
        )

    stage = _STAGE_RECEIPT_RE.search(text)
    if stage and stage.group(1).lower() != "true":
        return ToolOutcome(
            status=STATUS_FAILED,
            tool_name=name,
            result=text,
            evidence=evidence,
            reason="stage_receipt_empty",
        )

    queued_tool = name in _QUEUED_DELIVERY_TOOLS
    queued_text = bool(_QUEUED_TEXT_RE.search(text))
    if (queued_tool or queued_text) and not ids:
        return ToolOutcome(
            status=STATUS_QUEUED,
            tool_name=name,
            result=text,
            evidence=evidence,
            reason="queued_without_receipt",
        )

    return ToolOutcome(
        status=STATUS_COMPLETED if requested_status == STATUS_COMPLETED else requested_status,
        tool_name=name,
        result=text,
        requested=requested,
        succeeded=succeeded,
        failed=failed,
        evidence=evidence,
        reason="ok",
    )


def classify_tool_result_status(result: Optional[str], requested_status: str = STATUS_COMPLETED) -> str:
    """Compatibility wrapper used by the existing audit recorder."""
    return classify_tool_outcome(result, requested_status=requested_status).status


def is_non_success_status(status: str) -> bool:
    return str(status or "").strip().lower() in _NON_SUCCESS


def outcomes_from_messages(messages: list[dict[str, Any]] | None) -> list[ToolOutcome]:
    """Classify tool-role messages that belong to the current turn."""
    collected: list[ToolOutcome] = []
    for message in reversed(messages or []):
        role = message.get("role")
        if role == "user":
            break
        if role != "tool":
            continue
        name = str(message.get("name") or "")
        content = message.get("content")
        collected.append(classify_tool_outcome(str(content or ""), tool_name=name))
    collected.reverse()
    return collected

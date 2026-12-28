"""Executive summary builder for Development thread assistant turns."""

from __future__ import annotations

import re
from typing import Any

from distr.core.comms.voice_guard import bound_complete_sentences, sanitize_owner_text

_CODE_FENCE_RE = re.compile(r"```[\s\S]*?```", re.M)
_MARKDOWN_HEADING_RE = re.compile(r"(?m)^\s{0,3}#{1,6}\s+")
_MARKDOWN_BULLET_RE = re.compile(r"(?m)^\s*(?:[-*+]|\d+\.)\s+")
_MARKDOWN_EMPHASIS_RE = re.compile(r"[*_`]+")
_ACTION_SENTENCE_RE = re.compile(
    r"\b(?:please|confirm|approve|choose|reconnect|add credits|let me know|which|should i|do you want|need your|waiting on you)\b|\?$",
    re.I,
)
_BLOCKED_STATUSES = frozenset({"waiting", "blocked", "failed", "error", "needs_input"})
_MULTI_BLOCK_RE = re.compile(r"(?m)^(?:\s*[-*+]\s+|\s*\d+\.\s+|#{1,6}\s+)")


def _strip_markdown_for_prose(text: str) -> str:
    raw = _CODE_FENCE_RE.sub(" ", str(text or ""))
    raw = _MARKDOWN_HEADING_RE.sub("", raw)
    raw = _MARKDOWN_BULLET_RE.sub("", raw)
    raw = _MARKDOWN_EMPHASIS_RE.sub("", raw)
    # Join non-empty lines into prose sentences.
    lines: list[str] = []
    for line in raw.splitlines():
        clean = line.strip()
        if not clean:
            continue
        if clean[-1] not in ".!?":
            clean += "."
        lines.append(clean)
    return " ".join(lines)


def _first_sentences(text: str, *, max_sentences: int = 2, max_chars: int = 240) -> str:
    cleaned = sanitize_owner_text(text, max_chars=max(max_chars * 2, 420))
    if not cleaned:
        return ""
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", cleaned) if s.strip()]
    selected = " ".join(sentences[:max_sentences])
    return bound_complete_sentences(selected, max_chars=max_chars)


def _human_check_name(name: str) -> str:
    clean = re.sub(r"[_\-]+", " ", str(name or "")).strip().lower()
    if "browser" in clean or "playwright" in clean or "ui" in clean:
        return "browser check"
    if "pytest" in clean or "test" in clean:
        return "test suite"
    if "lint" in clean:
        return "lint check"
    if "build" in clean or "type" in clean:
        return "build check"
    return clean or "verification"


def _build_proof_text(
    response_text: str,
    *,
    status: str,
    verification: dict[str, Any] | None,
) -> str:
    if isinstance(verification, dict) and verification:
        v_status = str(verification.get("status") or "").strip().lower()
        required = verification.get("required")
        skipped = bool(verification.get("skipped")) or v_status in {"skipped", "not_required", "none", "n/a"}
        passed = verification.get("passed")
        missing = verification.get("missing") or verification.get("pending") or []
        failed = verification.get("failed") or verification.get("failed_checks") or []
        reason = str(verification.get("reason") or verification.get("blocked_reason") or "").strip()

        if isinstance(missing, str):
            missing = [missing] if missing.strip() else []
        if isinstance(failed, str):
            failed = [failed] if failed.strip() else []

        if failed:
            check_label = _human_check_name(str(failed[0]))
            return sanitize_owner_text(f"{check_label.capitalize()} failed", max_chars=120).rstrip(".")

        if missing:
            check_label = _human_check_name(str(missing[0]))
            return sanitize_owner_text(f"Waiting on {check_label}", max_chars=120).rstrip(".")

        if required is False and not passed and v_status not in {"passed", "verified", "ok", "green"}:
            return ""

        if skipped and required is not True:
            return ""

        if passed is True or v_status in {"passed", "verified", "ok", "green", "completed"}:
            if verification.get("ran") == 0 and required is False:
                return ""
            return "Verified cleanly"

        if passed is False or v_status in {"blocked", "pending", "incomplete", "waiting", "failed"}:
            if reason:
                if re.search(r"browser|playwright", reason, re.I):
                    return "Waiting on browser check"
                clean_reason = sanitize_owner_text(reason, max_chars=120).rstrip(".")
                if clean_reason:
                    return clean_reason
            if v_status == "failed":
                return "Verification failed"
            return "Verification still needed"

    if status in {"blocked", "waiting"}:
        if re.search(r"browser\s+(?:verification|check)|playwright", response_text, re.I):
            return "Waiting on browser check"
        if re.search(r"required\s+verification\s+has\s+not\s+passed|verification\s+(?:pending|required|incomplete)", response_text, re.I):
            return "Verification still needed"

    return ""


def _build_your_call(
    prose: str,
    *,
    status: str,
    proof: str,
    needs_input: bool,
) -> str:
    if not needs_input and status not in _BLOCKED_STATUSES:
        return ""

    cleaned = sanitize_owner_text(prose, max_chars=480)
    if cleaned:
        sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", cleaned) if s.strip()]
        for sentence in sentences:
            if _ACTION_SENTENCE_RE.search(sentence):
                return bound_complete_sentences(sentence, max_chars=180)

    if "browser check" in proof.lower():
        return "Run or confirm the browser check so this can be marked complete."
    if status in {"failed", "error"}:
        return "Review the failure reason and retry once the blocker is resolved."
    if status == "blocked":
        return "Resolve the blocker or confirm how you want to proceed."
    return "Reply with your decision so the thread can continue."


def build_thread_executive_summary(
    response_text: str,
    *,
    status: str = "completed",
    verification: dict | None = None,
    needs_input: bool = False,
) -> dict[str, Any]:
    """Build a compact, leak-free executive summary for a Development thread assistant turn.

    Returns ``{"outcome": str, "proof": str, "your_call": str, "show_card": bool}``.
    """
    raw = str(response_text or "").strip()
    norm_status = str(status or "completed").strip().lower()
    prose = _strip_markdown_for_prose(raw)

    outcome = _first_sentences(prose, max_sentences=2, max_chars=240)
    if not outcome:
        if norm_status in {"failed", "error"}:
            outcome = "The run stopped before finishing cleanly."
        elif norm_status in {"waiting", "blocked", "needs_input"} or needs_input:
            outcome = "Paused and waiting on your input before continuing."

    proof = _build_proof_text(raw, status=norm_status, verification=verification)
    your_call = _build_your_call(prose, status=norm_status, proof=proof, needs_input=bool(needs_input))

    has_structured_blocks = (
        "```" in raw
        or "\n\n" in raw
        or bool(_MULTI_BLOCK_RE.search(raw))
    )
    is_long_or_structured = len(raw) >= 260 or has_structured_blocks
    show_card = bool(your_call or proof or (is_long_or_structured and outcome))

    return {
        "outcome": outcome,
        "proof": proof,
        "your_call": your_call,
        "show_card": show_card,
    }

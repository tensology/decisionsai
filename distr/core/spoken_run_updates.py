"""One short, plain spoken line for desktop background updates about ticket and workflow runs.

Background producers (approval asks, workflow engagement, outcome-flow voice updates, Initiative
watchdog nudges) hand their written text to desktop speech. That text can be a raw approval prompt
plus its option, a context-packet dump, or one of several messages about the same stop. This module
turns those into one plain sentence and keeps one spoken line per run event. Written text on
Telegram is not touched: only the desktop speech hop calls this.
"""
from __future__ import annotations

import re
import threading
import time

_LOCK = threading.RLock()
_BURST_WINDOW_S = 3 * 60

_state = {
    "phase": "",          # last phase label seen, e.g. "Phase 3"
    "ticket": "",         # last ticket title seen
    "terminal_at": None,   # when a failed/stopped/cancelled line was last spoken
    "terminal_key": "",   # which run that line was about
}

_TERMINAL = {"failed", "stopped", "cancelled", "watchdog"}


def reset_spoken_run_updates(*, keep_context: bool = False) -> None:
    with _LOCK:
        phase, ticket = _state["phase"], _state["ticket"]
        _state.update(phase="", ticket="", terminal_at=None, terminal_key="")
        if keep_context:
            _state["phase"], _state["ticket"] = phase, ticket


def note_background_text(text: str) -> None:
    """Remember which phase/ticket a background update is about, even if it is not spoken."""
    text = str(text or "")
    m = re.search(r"\bPhase\s+(\d+)\b", text)
    if not m:
        return
    with _LOCK:
        _state["phase"] = f"Phase {m.group(1)}"
        t = re.search(r"Phase\s+\d+\s*[—–-]\s*([^?.(\n]+?)(?:\?|\.|$|\s+is still)", text)
        if t:
            _state["ticket"] = t.group(1).strip()


def _subject() -> str:
    return _state["phase"] or "This run"


def _run_key(text: str) -> str:
    m = re.search(r"\bPhase\s+(\d+)\b", text)
    if m:
        return f"phase {m.group(1)}"
    return _state["phase"].lower()


def classify_run_update(text: str) -> str | None:
    """Kind of ticket/workflow/approval/watchdog update, or None for unrelated speech."""
    low = re.sub(r"\s+", " ", str(text or "")).strip().lower()
    if not low:
        return None
    if low.startswith("start work on") and "?" in low:
        return "approval_start"
    if low.startswith("continue after") and "?" in low:
        return "approval_continue"
    if low.startswith("sign off on") and "?" in low:
        return "approval_signoff"
    if "still in progress but" in low and "last run ended" in low:
        return "watchdog"
    if re.search(r"\bstopped the workflow for\b|\bworkflow stopped\b", low):
        return "stopped"
    if re.search(r"\bwas cancelled\b|\bwas canceled\b", low) and (
        "development" in low or "workflow" in low or "run" in low or "phase" in low
    ):
        return "cancelled"
    if re.search(r"\b(session|run|workflow)\b.*\bfailed\b|\bfailed on\b|couldn't finish the workflow", low):
        return "failed"
    if re.search(r"\bfinished the workflow for\b|\bfinished successfully\b", low) and ("workflow" in low or "phase" in low):
        return "completed"
    if "?." in low and ("phase" in low or "ticket" in low or "workflow" in low):
        return "approval_other"
    return None


def _sentence(kind: str, text: str) -> str:
    subject = _subject()
    low = text.lower()
    if kind == "approval_start":
        return f"{subject} is waiting for your go to start."
    if kind == "approval_continue":
        if "did not pass" in low or "stop and steer" in low or "retry" in low:
            return f"{subject} needs your decision on whether to continue after a step that didn't pass."
        return f"{subject} is waiting for your go to continue."
    if kind == "approval_signoff":
        return f"{subject} is waiting for your sign-off."
    if kind == "approval_other":
        return f"{subject} is waiting for your decision."
    if kind == "failed":
        if "credit limit" in low or "billing" in low:
            return f"{subject} stopped because the provider hit a credit limit."
        return f"{subject} failed."
    if kind == "stopped":
        return f"{subject} was stopped."
    if kind == "cancelled":
        return f"{subject} was cancelled."
    if kind == "watchdog":
        return f"{subject} is still marked in progress, but its last run failed."
    if kind == "completed":
        return f"{subject} finished."
    return text


def spoken_run_update(text: str, *, source: str = "", now: float | None = None) -> str | None:
    """Spoken text for one desktop background update.

    Returns the original text for unrelated speech, one plain sentence for a run update, or None
    when this update repeats a stop/failure already spoken for the same run.
    """
    if not str(source or "").startswith("background:"):
        return text
    original = str(text or "")
    now = time.monotonic() if now is None else now
    with _LOCK:
        note_background_text(original)
        kind = classify_run_update(original)
        if kind is None:
            return original
        if kind in _TERMINAL:
            key = _run_key(original)
            last_at = _state["terminal_at"]
            if last_at is not None and now - last_at <= _BURST_WINDOW_S:
                same_run = (not key) or (not _state["terminal_key"]) or key == _state["terminal_key"]
                if same_run:
                    return None
            _state["terminal_at"] = now
            _state["terminal_key"] = key
        spoken = _sentence(kind, original)
        words = spoken.split()
        if len(words) > 20:
            spoken = " ".join(words[:20]).rstrip(",;:") + "."
        return spoken

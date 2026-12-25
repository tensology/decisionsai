"""Live computer-use steering queue and thread-safe screen annotation bus.

Two lightweight, zero-GUI-dependency primitives shared by:
1. The enhanced ``computer_use`` loop (live mid-run voice/chat steering + annotations).
2. The click-through PySide6 ``ScreenAnnotationOverlay`` (draws labels, boxes, arrows,
   and checklists directly over any macOS app).
3. ``GeminiLiveDesktopSession`` (real-time audio + screen streaming with live tools).
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger("distr.core.agent.computer_use_live")

# ── Live Steering Queue ──────────────────────────────────────────────────────

_STEER_LOCK = threading.Lock()
_ACTIVE_EXECUTIONS: set[str] = set()
_STEERING_QUEUE: list[tuple[str, float]] = []


def mark_computer_use_active(execution_id: str, active: bool) -> None:
    """Register or unregister an active computer-use execution."""
    with _STEER_LOCK:
        if active:
            _ACTIVE_EXECUTIONS.add(str(execution_id))
        else:
            _ACTIVE_EXECUTIONS.discard(str(execution_id))
            if not _ACTIVE_EXECUTIONS:
                _STEERING_QUEUE.clear()


def is_computer_use_active() -> bool:
    """Return True if any computer-use loop or Live desktop session is running."""
    with _STEER_LOCK:
        return bool(_ACTIVE_EXECUTIONS)


def steer_computer_use(instruction: str) -> bool:
    """Push a live mid-run steering instruction for the active computer-use loop.

    Returns True when queued for an active run, False if no run is active.
    """
    text = " ".join(str(instruction or "").split()).strip()
    if not text:
        return False
    with _STEER_LOCK:
        if not _ACTIVE_EXECUTIONS:
            return False
        _STEERING_QUEUE.append((text[:600], time.time()))
        logger.info("ComputerUseLive: queued live steering note (%d chars)", len(text))
        return True


def consume_steering_instructions() -> List[str]:
    """Pop all pending steering instructions in FIFO order."""
    with _STEER_LOCK:
        if not _STEERING_QUEUE:
            return []
        items = [text for text, _ in _STEERING_QUEUE]
        _STEERING_QUEUE.clear()
        return items


def reset_steering_state() -> None:
    """Clear active executions and pending steering notes (for tests)."""
    with _STEER_LOCK:
        _ACTIVE_EXECUTIONS.clear()
        _STEERING_QUEUE.clear()


# ── Screen Annotation Bus ────────────────────────────────────────────────────

_VALID_KINDS = frozenset({"label", "box", "arrow", "checklist"})
_VALID_COLORS = {
    "cyan": "#22d3ee",
    "red": "#ef4444",
    "green": "#22c55e",
    "amber": "#f59e0b",
    "yellow": "#eab308",
    "orange": "#f97316",
    "blue": "#3b82f6",
    "purple": "#a855f7",
    "white": "#f8fafc",
}


def _clamp_norm(value: Any, default: float = 0.5) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if v != v:  # NaN
        return default
    return max(0.0, min(1.0, v))


def _normalize_color(raw: Any) -> str:
    text = str(raw or "cyan").strip().lower()
    if text in _VALID_COLORS:
        return _VALID_COLORS[text]
    if text.startswith("#") and len(text) in (4, 7):
        return text
    return _VALID_COLORS["cyan"]


class ScreenAnnotationBus:
    """Thread-safe registry of live screen annotations with subscriber notifications."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._annotations: Dict[str, Dict[str, Any]] = {}
        self._subscribers: List[Callable[[List[Dict[str, Any]]], None]] = []

    def subscribe(self, callback: Callable[[List[Dict[str, Any]]], None]) -> None:
        with self._lock:
            if callback not in self._subscribers:
                self._subscribers.append(callback)

    def unsubscribe(self, callback: Callable[[List[Dict[str, Any]]], None]) -> None:
        with self._lock:
            if callback in self._subscribers:
                self._subscribers.remove(callback)

    def _notify(self) -> None:
        with self._lock:
            snapshot = [dict(v) for v in self._annotations.values()]
            subs = list(self._subscribers)
        for cb in subs:
            try:
                cb(snapshot)
            except Exception:
                logger.debug("ScreenAnnotationBus subscriber error", exc_info=True)

    def add_annotation(
        self,
        *,
        kind: str = "label",
        text: str = "",
        norm_x: float = 0.5,
        norm_y: float = 0.5,
        norm_w: float = 0.15,
        norm_h: float = 0.08,
        to_x: Optional[float] = None,
        to_y: Optional[float] = None,
        color: str = "cyan",
        font_size: int = 16,
        items: Optional[List[Dict[str, Any]]] = None,
        annotation_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        k = str(kind or "label").strip().lower()
        if k not in _VALID_KINDS:
            k = "label"
        aid = str(annotation_id or "").strip() or f"ann-{uuid.uuid4().hex[:8]}"
        try:
            fs = max(10, min(64, int(font_size or 16)))
        except (TypeError, ValueError):
            fs = 16

        entry: Dict[str, Any] = {
            "id": aid,
            "kind": k,
            "text": str(text or "").strip()[:300],
            "norm_x": _clamp_norm(norm_x, 0.5),
            "norm_y": _clamp_norm(norm_y, 0.5),
            "norm_w": _clamp_norm(norm_w, 0.15),
            "norm_h": _clamp_norm(norm_h, 0.08),
            "to_x": _clamp_norm(to_x, 0.6) if to_x is not None else None,
            "to_y": _clamp_norm(to_y, 0.6) if to_y is not None else None,
            "color": _normalize_color(color),
            "font_size": fs,
            "items": [
                {"text": str(it.get("text") or "")[:120], "done": bool(it.get("done", False))}
                for it in (items or [])
                if isinstance(it, dict) and str(it.get("text") or "").strip()
            ],
            "updated_at": time.time(),
        }
        with self._lock:
            self._annotations[aid] = entry
        self._notify()
        return dict(entry)

    def clear_annotations(self, annotation_id: Optional[str] = None) -> int:
        with self._lock:
            if annotation_id:
                removed = 1 if self._annotations.pop(str(annotation_id).strip(), None) is not None else 0
            else:
                removed = len(self._annotations)
                self._annotations.clear()
        if removed:
            self._notify()
        return removed

    def list_annotations(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(v) for v in self._annotations.values()]


_GLOBAL_BUS = ScreenAnnotationBus()


def get_annotation_bus() -> ScreenAnnotationBus:
    return _GLOBAL_BUS

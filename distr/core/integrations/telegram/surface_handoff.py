"""Phase 1: Idle-Mac Auto-Handoff router for DecisionsAI Omni-Surface Control Plane.

Keeps routine completion and blocker notices quiet on macOS desktop while you
are actively typing or moving the mouse, and automatically promotes them to
Telegram once your Mac has been idle for ``idle_threshold_s`` (default 5 min).
Urgent/critical alerts and tasks started from Telegram always deliver to Telegram.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import sys
import threading
from typing import Callable, Literal, Optional

TargetSurface = Literal["desktop", "telegram", "both"]
UrgencyLevel = Literal["normal", "high", "critical"]

DEFAULT_HANDOFF_CONFIG_PATH = Path.home() / ".decisions" / "cache" / "surface_handoff.json"
DEFAULT_IDLE_THRESHOLD_S = 300.0


def read_macos_idle_seconds() -> float:
    """Return seconds since the last physical HID event on macOS (0.0 if unavailable)."""
    if sys.platform != "darwin":
        return 0.0
    try:
        import Quartz  # type: ignore

        return float(
            Quartz.CGEventSourceSecondsSinceLastEventType(
                Quartz.kCGEventSourceStateCombinedSessionState,
                Quartz.kCGAnyInputEventType,
            )
        )
    except Exception:
        return 0.0


@dataclass(frozen=True)
class HandoffDecision:
    target: TargetSurface
    reason: str
    idle_seconds: float
    threshold_seconds: float


class SurfaceHandoffRouter:
    """Routes completion/blocker alerts between Desktop and Telegram based on Mac idle state."""

    def __init__(
        self,
        *,
        idle_threshold_s: float = DEFAULT_IDLE_THRESHOLD_S,
        enabled: bool = True,
        idle_reader: Callable[[], float] = read_macos_idle_seconds,
        storage_path: Optional[Path | str] = DEFAULT_HANDOFF_CONFIG_PATH,
    ) -> None:
        self._lock = threading.Lock()
        self._idle_reader = idle_reader
        self._path = Path(storage_path).expanduser() if storage_path is not None else None
        self._enabled = bool(enabled)
        self._idle_threshold_s = max(10.0, float(idle_threshold_s))
        self._load()

    def _load(self) -> None:
        if self._path is None or not self._path.is_file():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if "enabled" in data:
                    self._enabled = bool(data["enabled"])
                if "idle_threshold_s" in data:
                    self._idle_threshold_s = max(10.0, float(data["idle_threshold_s"]))
        except Exception:
            pass

    def configure(self, *, enabled: Optional[bool] = None, idle_threshold_s: Optional[float] = None) -> dict[str, object]:
        with self._lock:
            if enabled is not None:
                self._enabled = bool(enabled)
            if idle_threshold_s is not None:
                self._idle_threshold_s = max(10.0, float(idle_threshold_s))
            cfg = {"enabled": self._enabled, "idle_threshold_s": self._idle_threshold_s}
            if self._path is not None:
                try:
                    self._path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = self._path.with_suffix(".tmp")
                    tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
                    tmp.replace(self._path)
                except Exception:
                    pass
            return cfg

    def decide_surface(
        self,
        *,
        origin_surface: str = "desktop",
        urgency: UrgencyLevel = "normal",
        idle_seconds_override: Optional[float] = None,
    ) -> HandoffDecision:
        with self._lock:
            enabled = self._enabled
            threshold = self._idle_threshold_s

        idle_s = float(idle_seconds_override) if idle_seconds_override is not None else float(self._idle_reader())
        origin = str(origin_surface or "desktop").strip().lower()

        if origin == "telegram":
            return HandoffDecision("telegram", "origin_telegram", round(idle_s, 1), threshold)
        if urgency == "critical":
            return HandoffDecision("both", "critical_alert", round(idle_s, 1), threshold)
        if not enabled:
            return HandoffDecision("desktop", "handoff_disabled", round(idle_s, 1), threshold)
        if idle_s >= threshold:
            return HandoffDecision("telegram", "mac_idle_promoted_to_telegram", round(idle_s, 1), threshold)
        return HandoffDecision("desktop", "user_active_at_desktop", round(idle_s, 1), threshold)


surface_handoff_router = SurfaceHandoffRouter()

__all__ = [
    "DEFAULT_HANDOFF_CONFIG_PATH",
    "DEFAULT_IDLE_THRESHOLD_S",
    "HandoffDecision",
    "SurfaceHandoffRouter",
    "TargetSurface",
    "UrgencyLevel",
    "read_macos_idle_seconds",
    "surface_handoff_router",
]

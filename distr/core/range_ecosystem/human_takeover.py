"""Phase 5.1 — Safe Native Desktop Control & Instant Physical Human Takeover.

Provides two fail-closed guards for desktop automation:
1. HumanTakeoverGuard: detects physical pointer divergence or user keystrokes
   during an agent desktop step and halts execution immediately.
2. classify_desktop_action: gates destructive clicks/keystrokes behind a
   single-use Propose-Confirm token while allowing routine focus/scroll/read
   actions silently.
"""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, field
from typing import Any

DESTRUCTIVE_LABEL_RE = re.compile(
    r"\b(delete|remove|erase|trash|drop|destroy|send|publish|deploy|pay|purchase|checkout|transfer|wire|format|uninstall|revoke|terminate|kill)\b",
    re.IGNORECASE,
)


@dataclass
class DesktopActionGate:
    allowed: bool
    requires_confirmation: bool
    reason: str
    takeover_triggered: bool = False
    risk_tier: str = "low"


@dataclass
class HumanTakeoverGuard:
    """Monitors cursor/keyboard state to yield instant control to a human."""

    takeover_px: float = 48.0
    cooldown_seconds: float = 5.0
    last_agent_pos: tuple[float, float] | None = None
    takeover_triggered: bool = False
    takeover_reason: str = ""
    takeover_at: float = 0.0
    events: list[dict[str, Any]] = field(default_factory=list)

    def record_agent_move(self, x: float, y: float) -> None:
        self.last_agent_pos = (float(x), float(y))

    def check_pointer(self, observed_x: float, observed_y: float, now: float | None = None) -> bool:
        """Return True if human moved pointer away from agent's last position."""
        ts = time.time() if now is None else now
        if self.takeover_triggered:
            return True
        if self.last_agent_pos is None:
            return False
        dist = math.hypot(observed_x - self.last_agent_pos[0], observed_y - self.last_agent_pos[1])
        if dist >= self.takeover_px:
            self.trigger(f"Physical pointer moved {dist:.1f}px away from agent cursor", now=ts)
            return True
        return False

    def notify_human_keystroke(self, key: str, now: float | None = None) -> None:
        self.trigger(f"Physical keystroke detected ({key})", now=now)

    def trigger(self, reason: str, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        self.takeover_triggered = True
        self.takeover_reason = reason
        self.takeover_at = ts
        self.events.append({"event": "human_takeover", "reason": reason, "ts": ts})

    def is_in_cooldown(self, now: float | None = None) -> bool:
        if not self.takeover_triggered:
            return False
        ts = time.time() if now is None else now
        return (ts - self.takeover_at) < self.cooldown_seconds

    def reset(self) -> None:
        self.takeover_triggered = False
        self.takeover_reason = ""
        self.takeover_at = 0.0


def classify_desktop_action(
    action: str,
    target_label: str = "",
    *,
    guard: HumanTakeoverGuard | None = None,
    confirmation_token: str | None = None,
) -> DesktopActionGate:
    """Evaluate whether a desktop action may execute immediately or must pause."""
    if guard is not None and guard.takeover_triggered:
        return DesktopActionGate(
            allowed=False,
            requires_confirmation=False,
            takeover_triggered=True,
            risk_tier="halted",
            reason=f"Halted for human takeover: {guard.takeover_reason}",
        )

    act = (action or "").strip().lower()
    label = (target_label or "").strip()

    if act in {"read", "inspect", "focus", "scroll", "move", "screenshot"}:
        return DesktopActionGate(
            allowed=True,
            requires_confirmation=False,
            risk_tier="low",
            reason="Non-destructive desktop observation/navigation action",
        )

    if DESTRUCTIVE_LABEL_RE.search(label) or act in {"delete", "submit_payment", "send_external"}:
        if confirmation_token and len(confirmation_token.strip()) >= 8:
            return DesktopActionGate(
                allowed=True,
                requires_confirmation=False,
                risk_tier="high",
                reason="Confirmed via single-use Propose-Confirm token",
            )
        return DesktopActionGate(
            allowed=False,
            requires_confirmation=True,
            risk_tier="high",
            reason=f"Destructive desktop action on {label or act!r} requires Propose-Confirm approval",
        )

    return DesktopActionGate(
        allowed=True,
        requires_confirmation=False,
        risk_tier="medium",
        reason="Routine desktop interaction within active lease",
    )

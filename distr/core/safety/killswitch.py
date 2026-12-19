"""Esc-twice emergency stop, user-input takeover detection, and held-key release tracking.

Adapted from Freefall's `safety/killswitch.py` and `brain/loop.py` (MIT):
- Pressing `Escape` twice within `window_s` (1.0 s) trips the emergency stop in
  every execution mode (`dry-run`, `background`, `drive`, `guide`).
- In `drive` and `dry-run` modes, deliberate user mouse or keyboard input pauses/stops
  the agent (`user_takeover`), with:
  - a `0.1 s` Return-key grace window right after closing a confirmation prompt so
    pressing Return to approve does not register as a takeover;
  - an `assistive` pointer-drift tolerance mode so head-pointer / gamepad micro-drift
    under `drift_px` does not abort runs while deliberate movement or clicks still do.
- `HeldInputState` records every held modifier/key/mouse button so an abort or
  disconnect always releases them cleanly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import threading
import time
from typing import Callable

from .acting_lease import desktop_acting_lease
from .commands import Command, ExecutionMode

RETURN_KEYS: frozenset[str] = frozenset({"return", "enter", "kp_enter"})


@dataclass
class HeldInputState:
    keys: set[str] = field(default_factory=set)
    mouse_buttons: set[str] = field(default_factory=set)

    def record(self, cmd: Command) -> None:
        if cmd.verb == "hold":
            if "mouse" in cmd.args:
                self.mouse_buttons.add(str(cmd.args["mouse"]))
            elif "key" in cmd.args:
                self.keys.add(str(cmd.args["key"]))
        elif cmd.verb == "release":
            if "mouse" in cmd.args:
                self.mouse_buttons.discard(str(cmd.args["mouse"]))
            elif cmd.args.get("key") == "all":
                self.keys.clear()
            elif "key" in cmd.args:
                self.keys.discard(str(cmd.args["key"]))

    @property
    def any_held(self) -> bool:
        return bool(self.keys or self.mouse_buttons)

    def drain_release_commands(self) -> list[Command]:
        """Return explicit release commands for everything still held, clearing state."""
        cmds: list[Command] = []
        for btn in sorted(self.mouse_buttons):
            cmds.append(Command("release", {"mouse": btn}, raw=f"release mouse {btn}"))
        if self.keys:
            for k in sorted(self.keys):
                cmds.append(Command("release", {"key": k}, raw=f"release {k}"))
        self.mouse_buttons.clear()
        self.keys.clear()
        return cmds


class EscTwiceKillSwitch:
    """Thread-safe Esc-twice emergency stop and user-input takeover monitor."""

    def __init__(
        self,
        *,
        window_s: float = 1.0,
        answer_grace_s: float = 0.10,
        assistive_pointer: bool = False,
        assistive_drift_px: float = 18.0,
        clock: Callable[[], float] = time.monotonic,
        on_trip: Callable[[str], None] | None = None,
    ) -> None:
        self.window_s = window_s
        self.answer_grace_s = answer_grace_s
        self.assistive_pointer = assistive_pointer
        self.assistive_drift_px = assistive_drift_px
        self._clock = clock
        self._on_trip = on_trip
        self._lock = threading.Lock()
        self._last_esc_t: float | None = None
        self._confirm_open: bool = False
        self._confirm_closed_t: float = float("-inf")
        self.tripped_reason: str | None = None
        self.held = HeldInputState()

    @property
    def tripped(self) -> bool:
        return self.tripped_reason is not None

    def reset(self) -> None:
        with self._lock:
            self._last_esc_t = None
            self._confirm_open = False
            self._confirm_closed_t = float("-inf")
            self.tripped_reason = None

    def set_confirmation_open(self, is_open: bool) -> None:
        with self._lock:
            if self._confirm_open and not is_open:
                self._confirm_closed_t = self._clock()
            self._confirm_open = is_open

    def on_key_press(self, key: str, *, mode: ExecutionMode = "background") -> bool:
        """Record a physical user key press. Returns True if the killswitch tripped."""
        norm = (key or "").strip().lower()
        now = self._clock()
        callback_reason: str | None = None
        with self._lock:
            if self.tripped_reason is not None:
                return True
            if norm in ("escape", "esc"):
                if self._last_esc_t is not None and 0.0 <= (now - self._last_esc_t) <= self.window_s:
                    self.tripped_reason = "esc_twice_emergency_stop"
                    callback_reason = self.tripped_reason
                else:
                    self._last_esc_t = now
                    return False
            elif mode in ("drive", "dry-run"):
                if self._confirm_open:
                    return False
                if norm in RETURN_KEYS and 0.0 <= (now - self._confirm_closed_t) <= self.answer_grace_s:
                    return False
                self.tripped_reason = f"user_keyboard_takeover:{norm or 'key'}"
                callback_reason = self.tripped_reason

        if callback_reason:
            desktop_acting_lease.force_release(reason=callback_reason)
            if self._on_trip is not None:
                self._on_trip(callback_reason)
        return callback_reason is not None

    def on_pointer_activity(
        self,
        *,
        dx: float = 0.0,
        dy: float = 0.0,
        clicked: bool = False,
        mode: ExecutionMode = "background",
    ) -> bool:
        """Record physical user pointer movement/click. Background & Guide allow user work uninterrupted."""
        if mode not in ("drive", "dry-run"):
            return False
        dist = math.hypot(dx, dy)
        if not clicked:
            min_move = self.assistive_drift_px if self.assistive_pointer else 2.0
            if dist < min_move:
                return False

        callback_reason: str | None = None
        with self._lock:
            if self._confirm_open:
                return False
            if self.tripped_reason is None:
                self.tripped_reason = "user_mouse_click_takeover" if clicked else "user_mouse_move_takeover"
                callback_reason = self.tripped_reason

        if callback_reason:
            desktop_acting_lease.force_release(reason=callback_reason)
            if self._on_trip is not None:
                self._on_trip(callback_reason)
        return callback_reason is not None

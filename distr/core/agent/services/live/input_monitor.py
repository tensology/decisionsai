"""Listen-only keyboard monitor for Decisions Live (macOS).

Watches physical key presses while a Live session is active, like FreeFall's
InputTap:
- Esc twice within 1.0 s -> emergency stop.
- Any other physical key-down while the agent is acting -> yield/interrupt.
- Keys the agent itself injected are ignored: Live-posted events carry
  DECISIONS_EVENT_TAG, and the sidecar's typing/key presses happen inside a
  short "agent keyboard busy" window marked by the runtime.

The tap only listens (kCGEventTapOptionListenOnly); it never swallows keys.
It runs on its own thread with its own CFRunLoop.
"""

from __future__ import annotations

import sys
import threading
import time
from typing import Callable, Optional

from distr.core.agent.services.live.background_input import DECISIONS_EVENT_TAG

ESCAPE_KEYCODE = 53
DOUBLE_ESCAPE_WINDOW_S = 1.0
# macOS CGEventFlags for Control + Option (Ctrl+Alt+1/2/3 tags blocked/wrong/sloppy without interrupting)
CTRL_OPT_MOD_MASK = (1 << 18) | (1 << 19)
JANK_HOTKEY_SEVERITY: dict[int, str] = {
    18: "blocked",  # key '1'
    19: "wrong",    # key '2'
    20: "sloppy",   # key '3'
}


class DoubleEscapeDetector:
    """Feed Esc key-downs; True when the second arrives within the window."""

    def __init__(self, window_s: float = DOUBLE_ESCAPE_WINDOW_S) -> None:
        self.window_s = float(window_s)
        self._last: Optional[float] = None

    def reset(self) -> None:
        self._last = None

    def on_escape(self, t: float) -> bool:
        if self._last is not None and 0 <= t - self._last <= self.window_s:
            self._last = None
            return True
        self._last = t
        return False


class LiveKeyboardMonitor:
    def __init__(
        self,
        *,
        on_double_escape: Callable[[], None],
        on_user_key: Callable[[str], None],
        agent_keyboard_busy: Callable[[], bool],
        agent_acting: Callable[[], bool],
        on_jank_tag: Optional[Callable[[str], None]] = None,
        clock: Callable[[], float] = time.monotonic,
        suppress_double_escape_when_acting: bool = False,
        agent_acting_in_background: Optional[Callable[[], bool]] = None,
    ) -> None:
        self._on_double_escape = on_double_escape
        self._on_user_key = on_user_key
        self._agent_keyboard_busy = agent_keyboard_busy
        self._agent_acting = agent_acting
        self._on_jank_tag = on_jank_tag
        self._clock = clock
        self._suppress_double_escape_when_acting = bool(suppress_double_escape_when_acting)
        self._agent_acting_in_background = agent_acting_in_background
        self._swallow_next_escape_key_up = False
        self.escape = DoubleEscapeDetector()
        self._thread: Optional[threading.Thread] = None
        self._runloop = None
        self._tap = None
        self.active_filter_tap = False
        self.running = False
        self.available = False

    def filter_key_event(
        self,
        keycode: int,
        *,
        is_key_up: bool = False,
        user_data: int = 0,
        modifiers: int = 0,
        t: Optional[float] = None,
    ) -> tuple[str, bool]:
        """Classify a physical key event and return ``(outcome, deliver_to_foreground_app)``.

        - Single Escape always returns ``("single_escape", True)`` (delivered unchanged).
        - Double Escape within 1.0 s triggers ``on_double_escape`` and, when
          ``suppress_double_escape_when_acting`` is enabled while the agent is acting,
          returns ``("double_escape", False)`` (plus swallows the matching Escape key-up)
          so the abort gesture never types Escape into the foreground app.
        """
        if is_key_up:
            if user_data != DECISIONS_EVENT_TAG and keycode == ESCAPE_KEYCODE and self._swallow_next_escape_key_up:
                self._swallow_next_escape_key_up = False
                return "swallowed_double_escape_keyup", False
            return "ignored_keyup", True

        now = self._clock() if t is None else float(t)
        if user_data == DECISIONS_EVENT_TAG:
            return "ignored_injected", True
        if (int(modifiers) & CTRL_OPT_MOD_MASK) == CTRL_OPT_MOD_MASK and keycode in JANK_HOTKEY_SEVERITY:
            sev = JANK_HOTKEY_SEVERITY[keycode]
            if self._on_jank_tag is not None:
                self._on_jank_tag(sev)
            return f"jank_{sev}", True
        if keycode == ESCAPE_KEYCODE:
            was_acting = bool(self._agent_acting())
            if self.escape.on_escape(now):
                suppress = bool(self._suppress_double_escape_when_acting and was_acting)
                if suppress:
                    self._swallow_next_escape_key_up = True
                self._on_double_escape()
                return "double_escape", (not suppress)
            # A single Esc is left alone (unchanged for apps and existing preemption).
            return "single_escape", True
        if self._agent_keyboard_busy():
            return "ignored_injected", True
        if self._agent_acting():
            # Window-aware arbitration: if the agent is acting strictly in a background
            # bound window, physical typing in the user's foreground window does not abort it.
            if self._agent_acting_in_background is not None:
                try:
                    if bool(self._agent_acting_in_background()):
                        return "ignored_background_agent", True
                except Exception:
                    pass
            self._on_user_key("physical_keyboard_override")
            return "yield", True
        return "ignored_idle", True

    # Pure decision logic, testable without a real event tap.
    def handle_key_down(
        self,
        keycode: int,
        *,
        user_data: int = 0,
        modifiers: int = 0,
        t: Optional[float] = None,
    ) -> str:
        outcome, _deliver = self.filter_key_event(
            keycode,
            is_key_up=False,
            user_data=user_data,
            modifiers=modifiers,
            t=t,
        )
        return outcome

    def start(self) -> bool:
        if sys.platform != "darwin" or self.running:
            return self.running
        ready = threading.Event()

        def _run() -> None:
            try:
                import Quartz
                mask = Quartz.CGEventMaskBit(Quartz.kCGEventKeyDown)
                if self._suppress_double_escape_when_acting and hasattr(Quartz, "kCGEventKeyUp"):
                    mask |= Quartz.CGEventMaskBit(Quartz.kCGEventKeyUp)

                def _cb(proxy, etype, event, refcon):
                    try:
                        if etype in (Quartz.kCGEventTapDisabledByTimeout, Quartz.kCGEventTapDisabledByUserInput):
                            if self._tap is not None:
                                Quartz.CGEventTapEnable(self._tap, True)
                            return event
                        is_down = (etype == Quartz.kCGEventKeyDown)
                        is_up = hasattr(Quartz, "kCGEventKeyUp") and (etype == Quartz.kCGEventKeyUp)
                        if is_down or is_up:
                            code = int(Quartz.CGEventGetIntegerValueField(event, Quartz.kCGKeyboardEventKeycode))
                            tag = int(Quartz.CGEventGetIntegerValueField(event, Quartz.kCGEventSourceUserData))
                            flags = int(Quartz.CGEventGetFlags(event)) if hasattr(Quartz, "CGEventGetFlags") else 0
                            _outcome, deliver = self.filter_key_event(
                                code,
                                is_key_up=bool(is_up),
                                user_data=tag,
                                modifiers=flags,
                            )
                            if not deliver and self.active_filter_tap:
                                return None
                    except Exception:
                        pass
                    return event

                tap = None
                if self._suppress_double_escape_when_acting and hasattr(Quartz, "kCGEventTapOptionDefault"):
                    tap = Quartz.CGEventTapCreate(
                        Quartz.kCGSessionEventTap,
                        Quartz.kCGHeadInsertEventTap,
                        Quartz.kCGEventTapOptionDefault,
                        mask,
                        _cb,
                        None,
                    )
                    if tap is not None:
                        self.active_filter_tap = True
                if tap is None:
                    self.active_filter_tap = False
                    tap = Quartz.CGEventTapCreate(
                        Quartz.kCGSessionEventTap,
                        Quartz.kCGHeadInsertEventTap,
                        Quartz.kCGEventTapOptionListenOnly,
                        mask,
                        _cb,
                        None,
                    )
                if tap is None:
                    self.available = False
                    ready.set()
                    return
                self._tap = tap
                src = Quartz.CFMachPortCreateRunLoopSource(None, tap, 0)
                loop = Quartz.CFRunLoopGetCurrent()
                self._runloop = loop
                Quartz.CFRunLoopAddSource(loop, src, Quartz.kCFRunLoopCommonModes)
                Quartz.CGEventTapEnable(tap, True)
                self.available = True
                self.running = True
                ready.set()
                Quartz.CFRunLoopRun()
            except Exception:
                self.available = False
                ready.set()
            finally:
                self.running = False

        self._thread = threading.Thread(target=_run, name="live-keyboard-monitor", daemon=True)
        self._thread.start()
        ready.wait(timeout=2.0)
        return self.available

    def stop(self) -> None:
        loop = self._runloop
        self._runloop = None
        if loop is not None:
            try:
                import Quartz
                if self._tap is not None:
                    Quartz.CGEventTapEnable(self._tap, False)
                Quartz.CFRunLoopStop(loop)
            except Exception:
                pass
        self._tap = None
        self.active_filter_tap = False
        self._swallow_next_escape_key_up = False
        self.escape.reset()
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        self.running = False

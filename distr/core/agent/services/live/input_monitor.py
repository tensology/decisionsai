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
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._on_double_escape = on_double_escape
        self._on_user_key = on_user_key
        self._agent_keyboard_busy = agent_keyboard_busy
        self._agent_acting = agent_acting
        self._clock = clock
        self.escape = DoubleEscapeDetector()
        self._thread: Optional[threading.Thread] = None
        self._runloop = None
        self._tap = None
        self.running = False
        self.available = False

    # Pure decision logic, testable without a real event tap.
    def handle_key_down(self, keycode: int, *, user_data: int = 0, t: Optional[float] = None) -> str:
        now = self._clock() if t is None else float(t)
        if user_data == DECISIONS_EVENT_TAG:
            return "ignored_injected"
        if keycode == ESCAPE_KEYCODE:
            if self.escape.on_escape(now):
                self._on_double_escape()
                return "double_escape"
            # A single Esc is left alone (it does not kill the session).
            return "single_escape"
        if self._agent_keyboard_busy():
            return "ignored_injected"
        if self._agent_acting():
            self._on_user_key("physical_keyboard_override")
            return "yield"
        return "ignored_idle"

    def start(self) -> bool:
        if sys.platform != "darwin" or self.running:
            return self.running
        ready = threading.Event()

        def _run() -> None:
            try:
                import Quartz
                mask = Quartz.CGEventMaskBit(Quartz.kCGEventKeyDown)

                def _cb(proxy, etype, event, refcon):
                    try:
                        if etype in (Quartz.kCGEventTapDisabledByTimeout, Quartz.kCGEventTapDisabledByUserInput):
                            if self._tap is not None:
                                Quartz.CGEventTapEnable(self._tap, True)
                            return event
                        if etype == Quartz.kCGEventKeyDown:
                            code = int(Quartz.CGEventGetIntegerValueField(event, Quartz.kCGKeyboardEventKeycode))
                            tag = int(Quartz.CGEventGetIntegerValueField(event, Quartz.kCGEventSourceUserData))
                            self.handle_key_down(code, user_data=tag)
                    except Exception:
                        pass
                    return event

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
        self.escape.reset()
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        self.running = False

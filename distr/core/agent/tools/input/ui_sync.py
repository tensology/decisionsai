"""Event-driven pasteboard, window-focus, and UI condition synchronization (Phase 3 / WS-5).

Replaces blind 150-400 ms ``time.sleep()`` waits after ``Cmd+C``, ``Cmd+V``, and window-switch
shortcuts with sub-10 ms ``NSPasteboard.changeCount()``, CoreGraphics z-order window checks,
and Go sidecar ``await_ui_condition`` notifications.
"""

from __future__ import annotations

import os
import platform
import time
from typing import Callable


def get_pasteboard_change_count() -> int | None:
    """Return macOS ``NSPasteboard.generalPasteboard().changeCount()`` in ~4 us, or ``None``."""
    if platform.system() != "Darwin":
        return None
    try:
        from AppKit import NSPasteboard

        pb = NSPasteboard.generalPasteboard()
        if pb is None:
            return None
        val = pb.changeCount()
        return int(val) if isinstance(val, int) else int(val)
    except Exception:
        return None


def wait_for_pasteboard_change(
    prev_change_count: int | None,
    *,
    prev_text: str | None = None,
    get_text_fn: Callable[[], str | None] | None = None,
    timeout_s: float = 0.28,
    poll_s: float = 0.005,
) -> bool:
    """Return as soon as the OS pasteboard commits a new write after a copy keystroke."""
    deadline = time.monotonic() + max(0.01, float(timeout_s))
    step = max(0.002, float(poll_s))

    if prev_change_count is not None:
        while True:
            curr = get_pasteboard_change_count()
            if curr is not None and curr != prev_change_count:
                return True
            now = time.monotonic()
            if now >= deadline:
                return False
            time.sleep(min(step, deadline - now))

    if get_text_fn is not None:
        while True:
            try:
                curr_text = get_text_fn()
            except Exception:
                curr_text = None
            if curr_text is not None and curr_text != prev_text:
                return True
            now = time.monotonic()
            if now >= deadline:
                return False
            time.sleep(min(step, deadline - now))

    # Optional Go sidecar await_ui_condition fallback when UDS socket is active
    try:
        from distr.core.agent.tools.input.sidecar_http import get_sidecar_uds_client, sidecar_socket_path

        sock = sidecar_socket_path()
        if sock and os.path.exists(sock):
            res = get_sidecar_uds_client().call_tool(
                "await_ui_condition",
                {"kind": "clipboard_change", "timeout_ms": int(timeout_s * 1000)},
                timeout=max(0.5, timeout_s + 0.25),
                sock_path=sock,
            )
            return bool(res.get("satisfied"))
    except Exception:
        pass

    time.sleep(min(0.05, max(0.005, timeout_s)))
    return False


def wait_for_pasteboard_text_ready(
    expected_text: str,
    *,
    get_text_fn: Callable[[], str | None],
    already_verified: bool = False,
    timeout_s: float = 0.18,
    poll_s: float = 0.005,
) -> bool:
    """Return immediately (0 ms) when pasteboard already matches ``expected_text``."""
    if already_verified:
        return True
    deadline = time.monotonic() + max(0.01, float(timeout_s))
    step = max(0.002, float(poll_s))
    while True:
        try:
            if get_text_fn() == expected_text:
                return True
        except Exception:
            pass
        now = time.monotonic()
        if now >= deadline:
            return False
        time.sleep(min(step, deadline - now))


def get_active_window_signature() -> tuple[int, int] | None:
    """Return ``(frontmost_pid, topmost_window_id)`` on macOS in <0.5 ms, or ``None``."""
    if platform.system() != "Darwin":
        return None
    try:
        from AppKit import NSWorkspace
        from Quartz import (
            CGWindowListCopyWindowInfo,
            kCGNullWindowID,
            kCGWindowLayer,
            kCGWindowListExcludeDesktopElements,
            kCGWindowListOptionOnScreenOnly,
            kCGWindowNumber,
            kCGWindowOwnerPID,
        )

        front = NSWorkspace.sharedWorkspace().frontmostApplication()
        front_pid = int(front.processIdentifier()) if front is not None else 0
        top_win_id = 0
        for win in (
            CGWindowListCopyWindowInfo(
                kCGWindowListOptionOnScreenOnly | kCGWindowListExcludeDesktopElements,
                kCGNullWindowID,
            )
            or ()
        ):
            if int(win.get(kCGWindowLayer, 0) or 0) != 0:
                continue
            owner_pid = int(win.get(kCGWindowOwnerPID, 0) or 0)
            win_num = int(win.get(kCGWindowNumber, 0) or 0)
            if front_pid and owner_pid == front_pid:
                top_win_id = win_num
                break
            if top_win_id == 0 and win_num:
                top_win_id = win_num
        return (front_pid, top_win_id)
    except Exception:
        return None


def wait_for_window_change(
    prev_signature: tuple[int, int] | None,
    *,
    timeout_s: float = 0.35,
    poll_s: float = 0.008,
) -> bool:
    """Wait until frontmost PID or topmost window ID changes after Cmd+Tab / Cmd+`."""
    if prev_signature is None:
        time.sleep(min(0.06, max(0.01, float(timeout_s))))
        return False
    deadline = time.monotonic() + max(0.02, float(timeout_s))
    step = max(0.004, float(poll_s))
    while True:
        curr = get_active_window_signature()
        if curr is not None and curr != prev_signature:
            return True
        now = time.monotonic()
        if now >= deadline:
            return False
        time.sleep(min(step, deadline - now))


def wait_for_file_ready(path: str, *, timeout_s: float = 0.08, poll_s: float = 0.004) -> bool:
    """Verify a synchronously written output file exists and has non-zero size without blind sleep."""
    deadline = time.monotonic() + max(0.005, float(timeout_s))
    step = max(0.002, float(poll_s))
    while True:
        try:
            if os.path.isfile(path) and os.path.getsize(path) > 0:
                return True
        except OSError:
            pass
        now = time.monotonic()
        if now >= deadline:
            return os.path.exists(path)
        time.sleep(min(step, deadline - now))

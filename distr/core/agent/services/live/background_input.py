"""FreeFall-style Background-mode pointer actions for Decisions Live (macOS).

Goal: let the Live agent click, drag and scroll without moving the owner's real
mouse pointer, the way FreeFall's Background mode does:

1. Single left click: macOS Accessibility first. The element under the point
   (plus up to 4 parents) is focused when it is a text element
   (AXFocused = true) or pressed when it supports AXPress.
2. Otherwise the click/drag/scroll mouse events are posted straight to the
   target window's app with CGEventPostToPid. Events carry a Decisions tag in
   kCGEventSourceUserData so the keyboard monitor can tell them apart from
   the owner's own input. Per-process events skip the window server hit test, so
   each event carries the target window number in field 51 (which becomes
   NSEvent.windowNumber) and the point inside that window, measured from the
   window's top-left corner, via SkyLight SLEventSetWindowLocation. Without
   both, macOS delivers the click at the window's top-left corner (the title
   bar) or drops it, so nothing in the window reacts. Fields 91/92 are kept
   as FreeFall sets them.
3. Unavailable routes return a failure. Live requires one-time permission for foreground input.

Nothing here posts to the HID event stream, so the physical pointer stays put.
"""

from __future__ import annotations

import sys
import time
from typing import Any, Callable, Optional

DECISIONS_EVENT_TAG = 0x0DEC1510  # marker in kCGEventSourceUserData for Live-injected events

_PRIMARY_PRESS_ROLES = frozenset({
    "AXButton", "AXCheckBox", "AXRadioButton", "AXPopUpButton", "AXMenuButton",
    "AXMenuItem", "AXMenuBarItem", "AXLink", "AXDisclosureTriangle", "AXTab",
})
_FALLBACK_PRESS_ROLES = frozenset({
    "AXCell", "AXRow", "AXOutlineRow", "AXListItem", "AXGroup", "AXStaticText", "AXHeading", "AXImage",
})
_PRESS_ACTIONS = ("AXPress", "AXConfirm", "AXOpen")
_PRESS_ROLES = _PRIMARY_PRESS_ROLES | _FALLBACK_PRESS_ROLES
_NON_PRESSABLE_CONTAINERS = frozenset({
    "AXApplication", "AXWindow", "AXWebArea", "AXScrollArea", "AXSheet", "AXDrawer",
})
_TEXT_ROLES = frozenset({"AXTextField", "AXTextArea", "AXComboBox", "AXSearchField"})

_WINDOW_UNDER_POINTER = 91
_WINDOW_THAT_CAN_HANDLE = 92
_WINDOW_NUMBER = 51  # becomes NSEvent.windowNumber for events posted to a pid
_SKYLIGHT = "/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight"


def _result(ok: bool, via: str, **extra: Any) -> dict[str, Any]:
    out = {"ok": ok, "via": via, "moved_real_pointer": False}
    out.update(extra)
    return out


class MacBackgroundInput:
    """Background-mode click/drag/scroll delivery on macOS."""

    def __init__(
        self,
        *,
        ax_module: Any = None,
        quartz_module: Any = None,
        enabled: Optional[bool] = None,
        sleep: Callable[[float], None] = time.sleep,
        window_location_setter: Optional[Callable[[Any, float, float], None]] = None,
    ) -> None:
        self.bound_window = None
        self._ax = ax_module
        self._q = quartz_module
        self._enabled = (sys.platform == "darwin") if enabled is None else bool(enabled)
        self._sleep = sleep
        self._wl_setter = window_location_setter
        self._wl_loaded = window_location_setter is not None

    def _load_window_location_setter(self) -> bool:
        """Load SkyLight SLEventSetWindowLocation once; False if unavailable."""
        if self._wl_loaded:
            return self._wl_setter is not None
        self._wl_loaded = True
        try:
            import ctypes
            import objc  # type: ignore

            class _CGPoint(ctypes.Structure):
                _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

            fn = ctypes.CDLL(_SKYLIGHT).SLEventSetWindowLocation
            fn.argtypes = [ctypes.c_void_p, _CGPoint]
            fn.restype = None

            def setter(ev: Any, lx: float, ly: float) -> None:
                fn(objc.pyobjc_id(ev), _CGPoint(float(lx), float(ly)))

            self._wl_setter = setter
        except Exception:
            self._wl_setter = None
        return self._wl_setter is not None

    def _load(self) -> bool:
        if not self._enabled:
            return False
        try:
            if self._ax is None:
                import ApplicationServices as AS  # type: ignore
                self._ax = AS
            if self._q is None:
                import Quartz  # type: ignore
                self._q = Quartz
        except Exception:
            return False
        return True

    def available(self) -> bool:
        if not self._load():
            return False
        try:
            return bool(self._ax.AXIsProcessTrusted())
        except Exception:
            return False

    def _attr(self, elem: Any, name: str) -> Any:
        try:
            err, val = self._ax.AXUIElementCopyAttributeValue(elem, name, None)
        except Exception:
            return None
        return val if err == 0 else None

    def _actions(self, elem: Any) -> list[str]:
        try:
            err, names = self._ax.AXUIElementCopyActionNames(elem, None)
        except Exception:
            return []
        return [str(n) for n in (names or [])] if err == 0 else []

    def _ax_single_click(self, x: float, y: float) -> Optional[dict[str, Any]]:
        AS = self._ax
        if self.bound_window:
            try:
                from .target_resolver import _enable_app_web_accessibility
                app_el = AS.AXUIElementCreateApplication(int(self.bound_window[0]))
                _enable_app_web_accessibility(AS, app_el, int(self.bound_window[0]))
            except Exception:
                pass
        try:
            system = AS.AXUIElementCreateSystemWide()
            err, elem = AS.AXUIElementCopyElementAtPosition(system, float(x), float(y), None)
        except Exception:
            return None
        if err != 0 or elem is None:
            return None
        if self.bound_window and hasattr(AS, "AXUIElementGetPid"):
            try:
                perr, ep_pid = AS.AXUIElementGetPid(elem, None)
                if perr == 0 and int(ep_pid) != int(self.bound_window[0]):
                    return None
            except Exception:
                pass
        chain: list[tuple[Any, str]] = []
        node = elem
        for _ in range(10):
            if node is None:
                break
            role = str(self._attr(node, "AXRole") or "")
            if role in _NON_PRESSABLE_CONTAINERS:
                break
            chain.append((node, role))
            node = self._attr(node, "AXParent")

        # Pass 1: focus text inputs or press semantic controls (AXLink / AXButton / AXTab)
        # even when the hit point landed on a deeply nested child AXStaticText / AXImage inside AXWebArea.
        for cand, role in chain:
            if role in _TEXT_ROLES:
                try:
                    if AS.AXUIElementSetAttributeValue(cand, "AXFocused", True) == 0:
                        return _result(True, "ax-focus", role=role)
                except Exception:
                    pass
                return None
            if role in _PRIMARY_PRESS_ROLES:
                cand_actions = self._actions(cand)
                for act_name in _PRESS_ACTIONS:
                    if act_name in cand_actions:
                        try:
                            if AS.AXUIElementPerformAction(cand, act_name) == 0:
                                return _result(True, "ax-press", role=role, ax_action=act_name)
                        except Exception:
                            pass

        # Pass 2: clickable rows, cells, <div onclick> AXGroup cards, or leaf text/images.
        for cand, role in chain:
            if role in _FALLBACK_PRESS_ROLES:
                cand_actions = self._actions(cand)
                for act_name in _PRESS_ACTIONS:
                    if act_name in cand_actions:
                        try:
                            if AS.AXUIElementPerformAction(cand, act_name) == 0:
                                return _result(True, "ax-press", role=role, ax_action=act_name)
                        except Exception:
                            pass
        return None

    def window_at(self, x: float, y: float) -> Optional[tuple[int, int, float, float]]:
        """(pid, window_id, origin_x, origin_y) of the frontmost normal window under the point."""
        Q = self._q
        try:
            wins = Q.CGWindowListCopyWindowInfo(
                Q.kCGWindowListOptionOnScreenOnly | Q.kCGWindowListExcludeDesktopElements,
                Q.kCGNullWindowID,
            ) or []
        except Exception:
            return None
        for w in wins:  # front-to-back order
            try:
                if int(w.get("kCGWindowLayer", 0)) != 0:
                    continue
                b = w.get("kCGWindowBounds") or {}
                bx, by = float(b.get("X", 0)), float(b.get("Y", 0))
                bw, bh = float(b.get("Width", 0)), float(b.get("Height", 0))
                if bx <= x < bx + bw and by <= y < by + bh:
                    return int(w.get("kCGWindowOwnerPID")), int(w.get("kCGWindowNumber")), bx, by
            except Exception:
                continue
        return None

    def _source(self) -> Any:
        Q = self._q
        src = Q.CGEventSourceCreate(Q.kCGEventSourceStatePrivate)
        try:
            Q.CGEventSourceSetUserData(src, DECISIONS_EVENT_TAG)
        except Exception:
            pass
        return src

    def _aim(self, ev: Any, wid: int, origin: tuple[float, float], x: float, y: float) -> None:
        """Point a per-process event at window wid, at (x, y) in global points."""
        Q = self._q
        Q.CGEventSetIntegerValueField(ev, Q.kCGEventSourceUserData, DECISIONS_EVENT_TAG)
        Q.CGEventSetIntegerValueField(ev, _WINDOW_NUMBER, int(wid))
        Q.CGEventSetIntegerValueField(ev, _WINDOW_UNDER_POINTER, int(wid))
        Q.CGEventSetIntegerValueField(ev, _WINDOW_THAT_CAN_HANDLE, int(wid))
        assert self._wl_setter is not None
        self._wl_setter(ev, float(x) - float(origin[0]), float(y) - float(origin[1]))

    def _post_mouse(self, pid: int, wid: int, origin: tuple[float, float], etype: int, x: float, y: float,
                    button: int, click_state: int = 1, src: Any = None) -> None:
        Q = self._q
        ev = Q.CGEventCreateMouseEvent(src, etype, (float(x), float(y)), button)
        Q.CGEventSetIntegerValueField(ev, Q.kCGMouseEventClickState, int(click_state))
        self._aim(ev, wid, origin, x, y)
        Q.CGEventPostToPid(int(pid), ev)

    def _pid_click(self, x: float, y: float, action: str) -> Optional[dict[str, Any]]:
        target = self.window_at(x, y)
        if target is None:
            return None
        if self.bound_window and target[:2] != self.bound_window:
            return _result(False, "stale", error="target_changed")
        pid, wid, ox, oy = target
        if not self._load_window_location_setter():
            return _result(False, "pid-events", error="window_location_unavailable")
        Q = self._q
        src = self._source()
        if action == "right_click":
            down, up, btn, count = Q.kCGEventRightMouseDown, Q.kCGEventRightMouseUp, Q.kCGMouseButtonRight, 1
        else:
            down, up, btn = Q.kCGEventLeftMouseDown, Q.kCGEventLeftMouseUp, Q.kCGMouseButtonLeft
            count = 2 if action == "double_click" else 1
        try:
            self._post_mouse(pid, wid, (ox, oy), Q.kCGEventMouseMoved, x, y, Q.kCGMouseButtonLeft, src=src)
            for n in range(1, count + 1):
                self._post_mouse(pid, wid, (ox, oy), down, x, y, btn, click_state=n, src=src)
                self._sleep(0.02)
                self._post_mouse(pid, wid, (ox, oy), up, x, y, btn, click_state=n, src=src)
                if n < count:
                    self._sleep(0.06)
        except Exception as exc:
            return _result(False, "pid-events", error=str(exc))
        return _result(True, "pid-events", pid=pid, window_id=wid)

    def click(self, x: float, y: float, action: str = "click") -> dict[str, Any]:
        if not self.available():
            return _result(False, "unavailable", error="background_input_unavailable")
        action = action if action in ("click", "double_click", "right_click") else "click"
        if self.bound_window:
            target = self.window_at(x, y)
            if target is None:
                return _result(False, "unavailable", error="no_target_window")
            if target[:2] != self.bound_window:
                return _result(False, "stale", error="target_changed")
        if action == "click":
            ax = self._ax_single_click(x, y)
            if ax is not None and ax.get("ok"):
                return ax
        pid_res = self._pid_click(x, y, action)
        if pid_res is None:
            return _result(False, "unavailable", error="no_target_window")
        return pid_res

    def drag(
        self,
        fx: float,
        fy: float,
        tx: float,
        ty: float,
        *,
        steps: int = 20,
        duration_s: float = 0.3,
        abort_event: Optional[Any] = None,
        on_progress: Optional[Callable[[int, int, float, float], None]] = None,
    ) -> dict[str, Any]:
        if not self.available():
            return _result(False, "unavailable", error="background_input_unavailable")
        if abort_event is not None and abort_event.is_set():
            return _result(
                False,
                "pid-events",
                error="interrupted_by_user",
                interrupted=True,
                completed_steps=0,
                total_steps=max(2, int(steps)),
            )
        target = self.window_at(fx, fy)
        if target is None:
            return _result(False, "unavailable", error="no_target_window")
        if self.bound_window and target[:2] != self.bound_window:
            return _result(False, "stale", error="target_changed")
        pid, wid, ox, oy = target
        if not self._load_window_location_setter():
            return _result(False, "pid-events", error="window_location_unavailable")
        Q = self._q
        src = self._source()
        steps = max(2, int(steps))
        step_dt = max(0.0, float(duration_s) / float(steps))
        cur_x, cur_y = float(fx), float(fy)
        mouse_down_sent = False
        try:
            self._post_mouse(pid, wid, (ox, oy), Q.kCGEventMouseMoved, fx, fy, Q.kCGMouseButtonLeft, src=src)
            if abort_event is not None and abort_event.is_set():
                return _result(
                    False,
                    "pid-events",
                    error="interrupted_by_user",
                    interrupted=True,
                    completed_steps=0,
                    total_steps=steps,
                    stopped_at=(round(cur_x, 1), round(cur_y, 1)),
                )
            self._post_mouse(pid, wid, (ox, oy), Q.kCGEventLeftMouseDown, fx, fy, Q.kCGMouseButtonLeft, src=src)
            mouse_down_sent = True
            for i in range(1, steps + 1):
                if abort_event is not None and abort_event.is_set():
                    self._post_mouse(pid, wid, (ox, oy), Q.kCGEventLeftMouseUp, cur_x, cur_y, Q.kCGMouseButtonLeft, src=src)
                    return _result(
                        False,
                        "pid-events",
                        error="interrupted_by_user",
                        interrupted=True,
                        completed_steps=i - 1,
                        total_steps=steps,
                        stopped_at=(round(cur_x, 1), round(cur_y, 1)),
                    )
                t = i / steps
                cur_x = float(fx) + (float(tx) - float(fx)) * t
                cur_y = float(fy) + (float(ty) - float(fy)) * t
                self._post_mouse(
                    pid,
                    wid,
                    (ox, oy),
                    Q.kCGEventLeftMouseDragged,
                    cur_x,
                    cur_y,
                    Q.kCGMouseButtonLeft,
                    src=src,
                )
                if on_progress is not None:
                    try:
                        on_progress(i, steps, cur_x, cur_y)
                    except Exception:
                        pass
                if abort_event is not None:
                    if abort_event.wait(timeout=step_dt):
                        self._post_mouse(pid, wid, (ox, oy), Q.kCGEventLeftMouseUp, cur_x, cur_y, Q.kCGMouseButtonLeft, src=src)
                        return _result(
                            False,
                            "pid-events",
                            error="interrupted_by_user",
                            interrupted=True,
                            completed_steps=i,
                            total_steps=steps,
                            stopped_at=(round(cur_x, 1), round(cur_y, 1)),
                        )
                else:
                    self._sleep(step_dt)
            self._post_mouse(pid, wid, (ox, oy), Q.kCGEventLeftMouseUp, tx, ty, Q.kCGMouseButtonLeft, src=src)
        except Exception as exc:
            if mouse_down_sent:
                try:
                    self._post_mouse(pid, wid, (ox, oy), Q.kCGEventLeftMouseUp, cur_x, cur_y, Q.kCGMouseButtonLeft, src=src)
                except Exception:
                    pass
            return _result(False, "pid-events", error=str(exc))
        return _result(True, "pid-events", pid=pid, window_id=wid)

    def scroll(self, x: Optional[float], y: Optional[float], direction: str = "down", amount: int = 3) -> dict[str, Any]:
        if not self.available():
            return _result(False, "unavailable", error="background_input_unavailable")
        Q = self._q
        if x is None or y is None:
            try:
                loc = Q.CGEventGetLocation(Q.CGEventCreate(None))
                x, y = float(loc.x), float(loc.y)
            except Exception:
                return _result(False, "unavailable", error="no_scroll_point")
        target = self.window_at(float(x), float(y))
        if target is None:
            return _result(False, "unavailable", error="no_target_window")
        if self.bound_window and target[:2] != self.bound_window:
            return _result(False, "stale", error="target_changed")
        pid, wid, ox, oy = target
        if not self._load_window_location_setter():
            return _result(False, "pid-events", error="window_location_unavailable")
        direction = (direction or "down").lower()
        dy = amount if direction == "up" else (-amount if direction == "down" else 0)
        dx = amount if direction == "left" else (-amount if direction == "right" else 0)
        try:
            src = self._source()
            ev = Q.CGEventCreateScrollWheelEvent(src, Q.kCGScrollEventUnitLine, 2, int(dy), int(dx))
            Q.CGEventSetLocation(ev, (float(x), float(y)))
            self._aim(ev, wid, (ox, oy), float(x), float(y))
            Q.CGEventPostToPid(int(pid), ev)
        except Exception as exc:
            return _result(False, "pid-events", error=str(exc))
        return _result(True, "pid-events", pid=pid, window_id=wid)

"""Best-effort OS context capture (active app, window bounds, AX element, secure field).

Designed for low-overhead use inside recorder_worker.py:
- Caches foreground app/window/focus metadata briefly (~150ms) so fast typing
  does not spam macOS Accessibility IPC.
- Detects AXSecureTextField (password inputs) so secrets are never written to
  recording JSON files.
- Degrades cleanly to empty dicts on non-macOS or when Accessibility permission
  is unavailable.
"""

from __future__ import annotations

import logging
import sys
import time
from typing import Any

logger = logging.getLogger(__name__)

_SECURE_ROLES = frozenset({"AXSecureTextField"})
_SECURE_SUBROLES = frozenset({"AXSecureTextField"})


class MacContextProvider:
    """Lightweight macOS AppKit + Accessibility context provider with short TTL cache."""

    def __init__(self, *, focus_cache_ttl_s: float = 0.15) -> None:
        self._focus_cache_ttl_s = max(0.02, float(focus_cache_ttl_s))
        self._last_focus_mono = 0.0
        self._last_focus_ctx: dict[str, Any] = {}
        self._enabled = sys.platform == "darwin"

    def _ax_attr(self, element: Any, attr: str) -> Any:
        if element is None:
            return None
        try:
            from ApplicationServices import AXUIElementCopyAttributeValue
            err, val = AXUIElementCopyAttributeValue(element, attr, None)
            return val if err == 0 else None
        except Exception:
            return None

    def _extract_bounds(self, window_el: Any) -> dict[str, float] | None:
        if window_el is None:
            return None
        try:
            from ApplicationServices import AXValueGetValue, kAXValueCGPointType, kAXValueCGSizeType
            pos_val = self._ax_attr(window_el, "AXPosition")
            size_val = self._ax_attr(window_el, "AXSize")
            if pos_val is None or size_val is None:
                return None
            ok_p, pt = AXValueGetValue(pos_val, kAXValueCGPointType, None)
            ok_s, sz = AXValueGetValue(size_val, kAXValueCGSizeType, None)
            if ok_p and ok_s:
                return {
                    "x": round(float(pt.x), 1),
                    "y": round(float(pt.y), 1),
                    "w": round(float(sz.width), 1),
                    "h": round(float(sz.height), 1),
                }
        except Exception:
            pass
        return None

    def get_foreground_context(self) -> dict[str, Any]:
        """Return active app, window title/bounds, focused AX role, and is_secure_field."""
        if not self._enabled:
            return {}
        now = time.monotonic()
        if (now - self._last_focus_mono) < self._focus_cache_ttl_s and self._last_focus_ctx:
            return dict(self._last_focus_ctx)

        ctx: dict[str, Any] = {}
        try:
            from AppKit import NSWorkspace
            ws = NSWorkspace.sharedWorkspace()
            app = ws.frontmostApplication()
            if app is not None:
                name = app.localizedName()
                bid = app.bundleIdentifier()
                pid = int(app.processIdentifier())
                if name:
                    ctx["app"] = str(name)
                if bid:
                    ctx["bundle_id"] = str(bid)
                ctx["pid"] = pid

                try:
                    from ApplicationServices import AXUIElementCreateApplication
                    app_el = AXUIElementCreateApplication(pid)
                    win_el = self._ax_attr(app_el, "AXFocusedWindow")
                    if win_el is not None:
                        wtitle = self._ax_attr(win_el, "AXTitle")
                        if wtitle:
                            ctx["window_title"] = str(wtitle)[:160]
                        bounds = self._extract_bounds(win_el)
                        if bounds:
                            ctx["window_bounds"] = bounds

                    focused_el = self._ax_attr(app_el, "AXFocusedUIElement")
                    if focused_el is not None:
                        role = str(self._ax_attr(focused_el, "AXRole") or "")
                        subrole = str(self._ax_attr(focused_el, "AXSubrole") or "")
                        if role:
                            ctx["focused_ax_role"] = role
                        is_secure = (role in _SECURE_ROLES) or (subrole in _SECURE_SUBROLES)
                        if is_secure:
                            ctx["is_secure_field"] = True
                except Exception:
                    pass
        except Exception:
            pass

        self._last_focus_mono = now
        self._last_focus_ctx = ctx
        return dict(ctx)

    def get_point_context(self, x: float, y: float) -> dict[str, Any]:
        """Return foreground context plus AX element metadata and relative window coords at (x, y)."""
        if not self._enabled:
            return {}
        ctx = self.get_foreground_context()
        bounds = ctx.get("window_bounds")
        if isinstance(bounds, dict) and bounds.get("w", 0) > 0 and bounds.get("h", 0) > 0:
            ctx["rel_x"] = round((float(x) - bounds["x"]) / bounds["w"], 4)
            ctx["rel_y"] = round((float(y) - bounds["y"]) / bounds["h"], 4)

        try:
            from ApplicationServices import (
                AXUIElementCopyElementAtPosition,
                AXUIElementCreateSystemWide,
            )
            sys_el = AXUIElementCreateSystemWide()
            err, el = AXUIElementCopyElementAtPosition(sys_el, float(x), float(y), None)
            if err == 0 and el is not None:
                role = self._ax_attr(el, "AXRole")
                title = self._ax_attr(el, "AXTitle")
                desc = self._ax_attr(el, "AXDescription")
                ident = self._ax_attr(el, "AXIdentifier")
                if role:
                    ctx["ax_role"] = str(role)
                if title:
                    ctx["ax_title"] = str(title)[:120]
                if desc:
                    ctx["ax_label"] = str(desc)[:120]
                if ident:
                    ctx["ax_identifier"] = str(ident)[:120]
                if str(role or "") in _SECURE_ROLES:
                    ctx["is_secure_field"] = True
        except Exception:
            pass

        return ctx

    def is_secure_field_focused(self) -> bool:
        """Return True if the currently focused UI element is a password/secure field."""
        if not self._enabled:
            return False
        return bool(self.get_foreground_context().get("is_secure_field"))

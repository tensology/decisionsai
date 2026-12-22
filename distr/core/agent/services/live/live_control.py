"""Window-scoped input and local evidence for Basejump Live."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
import uuid
from pathlib import Path

from .gemini_live_desktop import normalize_press_keys, _post_macos_keys


class LiveHistory:
    def __init__(self, directory=None):
        if directory is not None:
            root = Path(directory)
        else:
            from .diagnostic_log import default_runs_root

            root = default_runs_root()
        self.path = root / (time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:10] + ".jsonl")

    def record(self, kind, **fields):
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            row = json.dumps(dict(time=time.time(), event=kind, **fields), ensure_ascii=False)
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "a", encoding="utf8") as stream:
                stream.write(row + "\n")
        except (OSError, ValueError, TypeError):
            logging.getLogger(__name__).warning("Live history unavailable", exc_info=True)


class WindowControl:
    """Bind input to a visible window. Never infer a keyboard target from OS focus."""

    def __init__(self, bg, displays):
        self.bg = bg
        self.displays = displays
        self.target = None

    def windows(self):
        q = self.bg._q
        for w in q.CGWindowListCopyWindowInfo(
            q.kCGWindowListOptionOnScreenOnly | q.kCGWindowListExcludeDesktopElements, 0
        ) or ():
            if int(w.get("kCGWindowLayer", 0)) != 0:
                continue
            b = w["kCGWindowBounds"]
            x, y = float(b["X"]), float(b["Y"])
            bw, bh = float(b["Width"]), float(b["Height"])
            if bw <= 0 or bh <= 0:
                continue
            cx, cy = x + bw / 2.0, y + bh / 2.0
            if any(
                d.x <= cx < d.x + d.width and d.y <= cy < d.y + d.height
                for d in self.displays
            ):
                yield (int(w["kCGWindowOwnerPID"]), int(w["kCGWindowNumber"])), str(w.get("kCGWindowOwnerName", ""))

    def select(self, name):
        self.target = None
        wanted = name.strip().casefold()
        if not wanted:
            return None
        all_wins = list(self.windows())
        matches = [t for t, owner in all_wins if owner.casefold() == wanted]
        if not matches:
            matches = [t for t, owner in all_wins if wanted in owner.casefold() or owner.casefold() in wanted]
        if matches:
            self.target = matches[0]
            return {"ok": True, "via": "window-binding", "activated": False, "pid": matches[0][0], "window_id": matches[0][1]}
        return None

    def activate(self, name):
        """Bind AND bring the matching macOS app window to the foreground."""
        bound = self.select(name)
        if not bound:
            return None
        pid, wid = self.target
        activated = False
        try:
            import AppKit  # type: ignore

            app_inst = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(int(pid))
            if app_inst is not None:
                opts = getattr(AppKit, "NSApplicationActivateIgnoringOtherApps", 1 << 1)
                activated = bool(app_inst.activateWithOptions_(opts))
        except Exception:
            activated = False
        try:
            ax = self.bg._ax
            attr = self.bg._attr
            if ax is not None and attr is not None:
                app_el = ax.AXUIElementCreateApplication(int(pid))
                try:
                    if ax.AXUIElementSetAttributeValue(app_el, "AXFrontmost", True) == 0:
                        activated = True
                except Exception:
                    pass
                for win in attr(app_el, "AXWindows") or ():
                    if self._matches(win, wid):
                        try:
                            ax.AXUIElementSetAttributeValue(win, "AXMain", True)
                        except Exception:
                            pass
                        try:
                            ax.AXUIElementPerformAction(win, "AXRaise")
                        except Exception:
                            pass
                        break
        except Exception:
            pass
        if not activated:
            try:
                import AppKit  # type: ignore

                front_now = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
                if front_now is not None and int(front_now.processIdentifier()) == int(pid):
                    activated = True
            except Exception:
                pass
        return {"ok": True, "via": "ax_and_nsrunningapplication", "activated": activated, "pid": pid, "window_id": wid}

    def bind_point(self, point):
        hit = self.bg.window_at(*point)
        self.target = hit[:2] if hit and hit[:2] in dict(self.windows()) else None

    def foreground_target(self, point):
        """Resolve the exact app and window that a one-shot approval would affect."""
        if point:
            hit = self.bg.window_at(*point)
            target = hit[:2] if hit else None
            return target, dict(self.windows()).get(target)
        import AppKit
        active = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
        if active and active.processIdentifier() != os.getpid():
            pid = active.processIdentifier()
            app = self.bg._ax.AXUIElementCreateApplication(pid)
            window = self.bg._attr(app, "AXFocusedWindow")
            for target, name in self.windows():
                if target[0] == pid and window is not None and self._matches(window, target[1]):
                    return target, name
        return None, None

    def safe(self):
        if not self.target or self.target not in dict(self.windows()):
            return False
        pid, wid = self.target
        import AppKit
        active = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
        return bool(active and pid not in (os.getpid(), active.processIdentifier()))

    _GRID_PREFIX = b"G64:"
    _GRID_W = 64
    _GRID_H = 36

    def signature(self):
        """Capture a downsampled color grid of the target window (excludes hover-pixel noise)."""
        if not self.target or self.target not in dict(self.windows()):
            return None
        q = self.bg._q
        img = q.CGWindowListCreateImage(q.CGRectNull, q.kCGWindowListOptionIncludingWindow,
                                       self.target[1], q.kCGWindowImageBoundsIgnoreFraming |
                                       q.kCGWindowImageNominalResolution)
        if img is None:
            return None
        data = q.CGDataProviderCopyData(q.CGImageGetDataProvider(img))
        if not data:
            return None
        try:
            width = int(q.CGImageGetWidth(img))
            height = int(q.CGImageGetHeight(img))
            bpr = int(q.CGImageGetBytesPerRow(img))
            bpp = max(1, int(q.CGImageGetBitsPerPixel(img)) // 8)
            raw = bytes(data)
            if width > 0 and height > 0 and bpr > 0 and len(raw) >= height * bpr:
                gw, gh = self._GRID_W, self._GRID_H
                out = bytearray(self._GRID_PREFIX)
                for gy in range(gh):
                    py = (gy * height) // gh
                    row_off = py * bpr
                    for gx in range(gw):
                        px = (gx * width) // gw
                        off = row_off + px * bpp
                        if off + 2 < len(raw):
                            out.extend(raw[off:off + 3])
                        elif off < len(raw):
                            out.append(raw[off])
                        else:
                            out.append(0)
                return bytes(out)
        except Exception:
            pass
        return hashlib.blake2s(data, digest_size=12).digest()

    @classmethod
    def signature_from_image(cls, image_obj) -> bytes | None:
        """Compute the 64x36 RGB grid signature from an in-memory PIL Image or capture payload."""
        if image_obj is None:
            return None
        img = image_obj
        if not hasattr(img, "convert") or not hasattr(img, "size"):
            from .diagnostic_log import _coerce_pil_image

            img = _coerce_pil_image(image_obj)
        if img is None:
            return None
        try:
            from PIL import Image as _PILImage

            rgb = img.convert("RGB")
            width, height = rgb.size
            if width <= 0 or height <= 0:
                return None
            small = rgb.resize((cls._GRID_W, cls._GRID_H), _PILImage.Resampling.NEAREST)
            return cls._GRID_PREFIX + small.tobytes()
        except Exception:
            return None

    @classmethod
    def visual_changed(
        cls,
        before,
        after,
        *,
        min_delta: int = 18,
        min_changed_ratio: float = 0.015,
    ) -> bool:
        """Return True only when the window meaningfully changed (filters hover/caret flicker)."""
        if before is None or after is None:
            return False
        if (
            isinstance(before, (bytes, bytearray))
            and isinstance(after, (bytes, bytearray))
            and before.startswith(cls._GRID_PREFIX)
            and after.startswith(cls._GRID_PREFIX)
            and len(before) == len(after)
            and len(before) > len(cls._GRID_PREFIX)
        ):
            p = len(cls._GRID_PREFIX)
            total = len(before) - p
            if total == 3 * cls._GRID_W * cls._GRID_H:
                changed = sum(
                    any(abs(before[i + j] - after[i + j]) >= min_delta for j in range(3))
                    for i in range(p, len(before), 3)
                )
                return changed / (total // 3) >= min_changed_ratio
            changed = sum(1 for a, b in zip(before[p:], after[p:]) if abs(a - b) >= min_delta)
            return (changed / total) >= min_changed_ratio
        return before != after

    def _type_unicode_to_pid(self, pid: int, text: str) -> bool:
        """Post UTF-16 Unicode keyboard events directly to ``pid`` (supports web contenteditable fields without stealing OS focus)."""
        Q = getattr(self.bg, "_q", None)
        if Q is None or not text:
            return False
        from .background_input import DECISIONS_EVENT_TAG

        src = Q.CGEventSourceCreate(Q.kCGEventSourceStatePrivate)
        try:
            Q.CGEventSourceSetUserData(src, DECISIONS_EVENT_TAG)
        except Exception:
            pass

        def _emit_chunk(chunk: str) -> None:
            if not chunk:
                return
            u16_len = len(chunk.encode("utf-16-le")) // 2
            for down in (True, False):
                ev = Q.CGEventCreateKeyboardEvent(src, 0, down)
                if ev is None:
                    raise RuntimeError("could not create pid unicode keyboard event")
                Q.CGEventKeyboardSetUnicodeString(ev, u16_len, chunk)
                Q.CGEventSetIntegerValueField(ev, Q.kCGEventSourceUserData, DECISIONS_EVENT_TAG)
                Q.CGEventPostToPid(int(pid), ev)
            time.sleep(0.008)

        def _emit_key(keycode: int) -> None:
            for down in (True, False):
                ev = Q.CGEventCreateKeyboardEvent(src, int(keycode), down)
                if ev is None:
                    raise RuntimeError(f"could not create pid keycode event {keycode}")
                Q.CGEventSetIntegerValueField(ev, Q.kCGEventSourceUserData, DECISIONS_EVENT_TAG)
                Q.CGEventPostToPid(int(pid), ev)
            time.sleep(0.008)

        buf = ""
        for ch in text:
            if ch in ("\n", "\r"):
                if buf:
                    _emit_chunk(buf)
                    buf = ""
                _emit_key(36)
            elif ch == "\t":
                if buf:
                    _emit_chunk(buf)
                    buf = ""
                _emit_key(48)
            else:
                buf += ch
                if len(buf) >= 16:
                    _emit_chunk(buf)
                    buf = ""
        if buf:
            _emit_chunk(buf)
        return True

    def keyboard(self, tool, args):
        if not self.safe():
            return None
        pid, wid = self.target
        ax = self.bg._ax
        app = ax.AXUIElementCreateApplication(pid)
        attr = self.bg._attr
        window = attr(app, "AXFocusedWindow")
        if window is None or not self._matches(window, wid):
            return None
        if tool == "type_text":
            field = attr(app, "AXFocusedUIElement")
            text = str(args.get("text") or "")
            if not text or field is None or attr(field, "AXSubrole") == "AXSecureTextField":
                return None
            field_win = attr(field, "AXWindow")
            if field_win is not None and field_win != window and not self._matches(field_win, wid):
                return None
            role = str(attr(field, "AXRole") or "")
            before = attr(field, "AXValue")
            if role in ("AXTextField", "AXTextArea", "AXComboBox", "AXSearchField") and isinstance(before, str) and self.safe():
                err = ax.AXUIElementSetAttributeValue(field, "AXSelectedText", text)
                if not err:
                    # Event-driven fast receipt poll (2 ms intervals, 80 ms ceiling) instead of fixed 80 ms sleep
                    deadline = time.monotonic() + 0.08
                    while True:
                        after = attr(field, "AXValue")
                        if after != before and text in str(after or ""):
                            return {"ok": True, "via": "ax-text", "text_verified": True}
                        if time.monotonic() >= deadline:
                            break
                        time.sleep(0.002)
            # Fallback for web rich-text / contenteditable composers (e.g. Gmail Compose body)
            # where AXSelectedText / AXValue readback is unsupported on the DOM node.
            if self.safe() and self._type_unicode_to_pid(int(pid), text):
                return {"ok": True, "via": "pid-unicode"}
            return None
        mods, keys = normalize_press_keys(args.get("keys"))
        if len(keys) != 1 or ("cmd" in mods and keys[0].lower() in {"c", "x", "v", "tab", "space", " "}):
            return None
        before = None
        if not mods and keys[0] in {"backspace", "forward_delete"}:
            field = attr(app, "AXFocusedUIElement")
            if (field is not None and attr(field, "AXWindow") == window
                    and attr(field, "AXSubrole") != "AXSecureTextField"
                    and attr(field, "AXRole") in {"AXTextField", "AXTextArea", "AXSearchField", "AXComboBox"}):
                before = attr(field, "AXValue")
        if not self.safe():
            return None
        _post_macos_keys(mods, keys, pid=pid)
        if isinstance(before, str):
            deadline = time.monotonic() + 0.08
            while True:
                after = attr(field, "AXValue")
                if isinstance(after, str) and len(after) < len(before) and attr(app, "AXFocusedUIElement") == field:
                    return {"ok": True, "via": "pid-keys", "text_verified": True}
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.002)
        return {"ok": True, "via": "pid-keys"}

    _AX_GET_WINDOW_FN = None
    _AX_GET_WINDOW_LOADED = False

    @classmethod
    def _get_ax_window_fn(cls):
        if not cls._AX_GET_WINDOW_LOADED:
            cls._AX_GET_WINDOW_LOADED = True
            try:
                import ctypes

                lib = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
                cls._AX_GET_WINDOW_FN = lib._AXUIElementGetWindow
            except Exception:
                cls._AX_GET_WINDOW_FN = None
        return cls._AX_GET_WINDOW_FN

    @classmethod
    def _matches(cls, window, wid):
        import ctypes
        import objc

        fn = cls._get_ax_window_fn()
        if fn is None:
            return False
        number = ctypes.c_uint32()
        err = fn(ctypes.c_void_p(objc.pyobjc_id(window)), ctypes.byref(number))
        return err == 0 and number.value == wid

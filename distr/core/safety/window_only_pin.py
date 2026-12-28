"""Handle-pinned Window-Only isolation guard for single-window desktop sessions.

Adapted from Opensky's `app/window-only.js` (MIT) for DecisionsAI Basejump Live:
- Binds a grant to one native window by `(pid, window_id, token, frame, display_id,
  scale_factor, rotation)` — never by window title, which can be duplicated or spoofed.
- Re-verifies the exact pin before every capture, click, and typing chunk.
- Splits typed text into bounded chunks (`scoped_grapheme_chunks`) so a focus change
  mid-typing aborts immediately instead of leaking keystrokes into another app.
- Restricts pinned-window batches to safe scoped verbs (`validate_scoped_batch`).
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Iterator, Mapping, Sequence
import unicodedata

LOST_WINDOW_MSG = (
    "Window-only pin lost: the pinned window moved, resized, or lost focus. Re-pin the target window."
)
UNSUPPORTED_SCOPED_MSG = (
    "Window-only mode only allows verified clicks, plain typing, navigation keys, annotations, and wait."
)

_SAFE_SCOPED_KEYS = re.compile(
    r"^(?:tab|shift\+tab|left|right|up|down|home|end|pageup|pagedown|enter|return|escape)$",
    re.I,
)


class WindowOnlyError(RuntimeError):
    """Raised when a Window-Only isolation check fails closed."""


@dataclass(frozen=True)
class WindowRect:
    x: int
    y: int
    width: int
    height: int

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "WindowRect":
        return cls(
            x=int(raw["x"]),
            y=int(raw["y"]),
            width=int(raw["width"]),
            height=int(raw["height"]),
        )


@dataclass(frozen=True)
class WindowPin:
    pid: int
    window_id: str
    token: str
    frame: WindowRect
    display_id: str
    scale_factor: float = 1.0
    rotation: int = 0

    def matches(self, snapshot: Mapping[str, Any] | None) -> bool:
        if not isinstance(snapshot, Mapping):
            return False
        try:
            snap_pid = int(snapshot.get("pid") or 0)
            snap_wid = str(snapshot.get("window_id") or snapshot.get("id") or "")
            snap_tok = str(snapshot.get("token") or "")
            snap_frame = WindowRect.from_mapping(snapshot["frame"])
            snap_disp = str(snapshot.get("display_id") or "")
            snap_scale = float(snapshot.get("scale_factor", 1.0))
            snap_rot = int(snapshot.get("rotation", 0))
        except (KeyError, TypeError, ValueError):
            return False
        return (
            snap_pid == self.pid
            and snap_wid == self.window_id
            and snap_tok == self.token
            and snap_frame == self.frame
            and snap_disp == self.display_id
            and abs(snap_scale - self.scale_factor) < 1e-6
            and snap_rot == self.rotation
        )


def scoped_grapheme_chunks(text: str, *, max_utf16_units: int = 20) -> Iterator[str]:
    """Yield safe typing chunks bounded by UTF-16 code units (macOS CGEvent limit = 20).

    Splitting typing into small chunks lets `WindowOnlyGuard.verify()` run between chunks
    so a focus-stealing popup cannot capture the rest of a typed string.
    """
    if not text:
        return
    limit = max(1, int(max_utf16_units))
    buf: list[str] = []
    units = 0
    for ch in text:
        ch_units = 2 if ord(ch) > 0xFFFF else 1
        # Keep combining marks attached to their base character when possible
        is_combining = unicodedata.category(ch) in ("Mn", "Mc", "Me")
        if buf and not is_combining and (units + ch_units > limit):
            yield "".join(buf)
            buf = [ch]
            units = ch_units
        else:
            buf.append(ch)
            units += ch_units
    if buf:
        yield "".join(buf)


def validate_scoped_batch(steps: Sequence[Mapping[str, Any]]) -> None:
    """Validate that every step in a pinned-window batch is allowed in Window-Only mode."""
    for step in steps:
        verb = str(step.get("verb") or step.get("action") or "").strip().lower()
        if verb in ("label", "line", "box", "draw", "annotate", "annotate_screen", "wait", "zoom", "find", "check"):
            continue
        if verb in ("click", "double_click", "right_click", "move"):
            continue
        if verb in ("type", "type_text"):
            text_val = str(step.get("text") or "")
            if any(unicodedata.category(c) == "Cc" for c in text_val):
                raise WindowOnlyError("Window-only mode blocks control characters in typed text.")
            continue
        if verb in ("press", "press_keys", "key"):
            key_val = str(step.get("keys") or step.get("text") or "").strip()
            if _SAFE_SCOPED_KEYS.match(key_val):
                continue
            raise WindowOnlyError(f"Window-only mode blocks shortcut {key_val!r}.")
        raise WindowOnlyError(UNSUPPORTED_SCOPED_MSG)


class WindowOnlyGuard:
    """Enforces a single-window native pin with fail-closed re-verification."""

    def __init__(self) -> None:
        self._pin: WindowPin | None = None
        self._generation: int = 0

    @property
    def pin(self) -> WindowPin | None:
        return self._pin

    def clear(self) -> None:
        self._pin = None
        self._generation += 1

    def select(self, snapshot: Mapping[str, Any], *, expected_token: str) -> WindowPin:
        """Bind the guard to one verified native window snapshot."""
        self.clear()
        tok = str(snapshot.get("token") or "")
        wid = str(snapshot.get("window_id") or snapshot.get("id") or "")
        if not expected_token or tok != expected_token:
            raise WindowOnlyError(LOST_WINDOW_MSG)
        if not re.fullmatch(r"[1-9]\d{0,19}", wid):
            raise WindowOnlyError("Window-only pin requires a valid numeric native window_id.")
        try:
            frame = WindowRect.from_mapping(snapshot["frame"])
            pid = int(snapshot["pid"])
        except (KeyError, TypeError, ValueError) as exc:
            raise WindowOnlyError(LOST_WINDOW_MSG) from exc
        if pid <= 0 or frame.width <= 0 or frame.height <= 0:
            raise WindowOnlyError(LOST_WINDOW_MSG)
        pin = WindowPin(
            pid=pid,
            window_id=wid,
            token=tok,
            frame=frame,
            display_id=str(snapshot.get("display_id") or "primary"),
            scale_factor=float(snapshot.get("scale_factor", 1.0)),
            rotation=int(snapshot.get("rotation", 0)),
        )
        self._pin = pin
        return pin

    def verify(self, current_snapshot: Mapping[str, Any] | None) -> WindowPin:
        """Verify that the currently focused/captured window still matches the exact pin."""
        pin = self._pin
        if pin is None or not pin.matches(current_snapshot):
            raise WindowOnlyError(LOST_WINDOW_MSG)
        return pin

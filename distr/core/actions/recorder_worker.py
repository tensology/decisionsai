#!/usr/bin/env python3
"""
Standalone recorder worker - launched as a subprocess to avoid both:
  - fork() crash on macOS (CoreFoundation is not fork-safe with Qt threads)
  - spawn() SemLock pickle crash on Python 3.12+

Communicates with the parent via stdin (JSON commands) and stdout (JSON responses).
"""
import json
import logging
import math
import re
import select
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

# pynput imports - these need their own process on macOS for CFRunLoop access
from pynput import keyboard as pynput_keyboard
from pynput import mouse as pynput_mouse

# Defaults for noise compaction & runaway protection
DEFAULT_MOVE_MIN_INTERVAL_S = 0.08   # At most ~12.5 non-drag moves/sec
DEFAULT_MOVE_MIN_DISTANCE_PX = 16.0  # Ignore tiny cursor jitter during idle moves
DEFAULT_DRAG_MIN_INTERVAL_S = 0.025  # Finer resolution while dragging
DEFAULT_MAX_DURATION_S = 300.0       # 5-minute safety cap against forgotten recordings
DEFAULT_IDLE_TIMEOUT_S = 90.0        # Auto-stop after 90s of zero input

_MODIFIER_NAMES = frozenset({
    "shift", "shift_l", "shift_r",
    "ctrl", "ctrl_l", "ctrl_r",
    "alt", "alt_l", "alt_r", "option",
    "cmd", "cmd_l", "cmd_r", "command",
})


def _slugify(text):
    """Simple slugify without importing the full recorder module."""
    text = (text or "").lower().strip()
    text = re.sub(r"[^\w\s-]", "", text)
    text = re.sub(r"[\s_-]+", "-", text)
    return text.strip("-")[:80] or "recording"


def _send(msg):
    """Send a JSON message to parent on stdout."""
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def _recv_nowait():
    """Non-blocking read of a JSON command from stdin. Returns None if nothing available."""
    if select.select([sys.stdin], [], [], 0)[0]:
        line = sys.stdin.readline()
        if line:
            try:
                return json.loads(line.strip())
            except (json.JSONDecodeError, ValueError):
                pass
    return None


class RecordingSession:
    """Thread-safe event capture buffer with move compaction and hotkey filtering."""

    def __init__(
        self,
        *,
        move_min_interval_s: float = DEFAULT_MOVE_MIN_INTERVAL_S,
        move_min_distance_px: float = DEFAULT_MOVE_MIN_DISTANCE_PX,
        drag_min_interval_s: float = DEFAULT_DRAG_MIN_INTERVAL_S,
        context_provider=None,
    ):
        self._lock = threading.Lock()
        self.events: dict[str, dict] = {}
        self.event_counter = 0
        self.start_dt = datetime.now()
        self.last_event_time = self.start_dt
        self.last_activity_mono = time.monotonic()
        self.is_recording = True
        self.paused = False
        self._context_provider = context_provider

        self._move_min_interval_s = move_min_interval_s
        self._move_min_distance_px = move_min_distance_px
        self._drag_min_interval_s = drag_min_interval_s

        self._ctrl_held = False
        self._suppress_next_ctrl_release = False
        self._suppress_next_space_release = False
        self._pressed_modifiers: set[str] = set()
        self._mouse_button_held: str | None = None
        self._last_move_mono = 0.0
        self._last_move_pos: tuple[float, float] | None = None
        self._pending_move: tuple[float, float, datetime] | None = None
        self._in_secure_redaction = False

    def _append_locked(
        self,
        event_type: str,
        details: str,
        now: datetime | None = None,
        context: dict | None = None,
    ) -> str:
        now = now or datetime.now()
        self.event_counter += 1
        td = max(0.0, (now - self.last_event_time).total_seconds()) if self.last_event_time else 0.0
        key = f"{self.event_counter:02d}"
        entry = {
            "type": event_type,
            "details": details,
            "timestamp": now.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
            "time_since_last_event": f"{td:.3f}",
        }
        if context:
            entry["context"] = context
        self.events[key] = entry
        self.last_event_time = now
        self.last_activity_mono = time.monotonic()
        return key

    def _safe_foreground_context(self) -> dict:
        if self._context_provider is None:
            return {}
        try:
            return self._context_provider.get_foreground_context() or {}
        except Exception:
            return {}

    def _safe_point_context(self, x: float, y: float) -> dict:
        if self._context_provider is None:
            return {}
        try:
            return self._context_provider.get_point_context(x, y) or {}
        except Exception:
            return {}

    def _flush_pending_move_locked(self):
        if self._pending_move is not None:
            px, py, ts = self._pending_move
            self._pending_move = None
            self._append_locked("mouse", f"move, {px},{py}", now=ts)

    def add_initial_position(self, x: float, y: float):
        ctx = self._safe_foreground_context()
        with self._lock:
            self._last_move_pos = (x, y)
            self._last_move_mono = time.monotonic()
            self._append_locked("mouse", f"initial_position, {x},{y}", context=ctx or None)

    def toggle_pause(self) -> bool:
        with self._lock:
            self.paused = not self.paused
            if not self.paused:
                # Reset reference timestamp on resume so paused duration is never
                # baked into the next event's time_since_last_event.
                self.last_event_time = datetime.now()
                self.last_activity_mono = time.monotonic()
                self._pending_move = None
            return self.paused

    @staticmethod
    def get_key_name(key) -> str | None:
        try:
            if key.char is not None:
                return key.char
        except AttributeError:
            pass
        ks = str(key).replace("Key.", "").lower()
        if ks in ("cmd", "cmd_l", "cmd_r"):
            return "command"
        return ks

    @staticmethod
    def _is_ctrl_name(name: str | None) -> bool:
        return name in ("ctrl", "ctrl_l", "ctrl_r")

    @staticmethod
    def _is_esc_name(name: str | None) -> bool:
        return name in ("esc", "escape")

    def on_kb_press(self, key):
        with self._lock:
            name = self.get_key_name(key)
            if not name:
                return
            if self._is_ctrl_name(name):
                self._ctrl_held = True
            if not self.is_recording or self.paused:
                return
            # Never record Escape (global stop hotkey)
            if self._is_esc_name(name):
                return
            # Filter Ctrl+Space (pause/resume hotkey) and pop preceding Ctrl press
            if name == "space" and self._ctrl_held:
                self._suppress_next_space_release = True
                self._suppress_next_ctrl_release = True
                if self.event_counter > 0:
                    last_key = f"{self.event_counter:02d}"
                    last_ev = self.events.get(last_key)
                    if last_ev and last_ev.get("type") == "keyboard":
                        det = last_ev.get("details", "")
                        if det in ("Press ctrl", "Press ctrl_l", "Press ctrl_r"):
                            del self.events[last_key]
                            self.event_counter -= 1
                return
            # Deduplicate held modifier key repeats
            if name in _MODIFIER_NAMES:
                if name in self._pressed_modifiers:
                    return
                self._pressed_modifiers.add(name)

            # Never record plaintext keystrokes inside AXSecureTextField (password inputs)
            fg_ctx = self._safe_foreground_context()
            if fg_ctx.get("is_secure_field") and name not in ("enter", "return", "tab"):
                if not self._in_secure_redaction:
                    self._in_secure_redaction = True
                    self._append_locked("security", "redacted_secret_input", context=fg_ctx)
                return
            self._in_secure_redaction = False
            self._append_locked("keyboard", f"Press {name}", context=fg_ctx or None)

    def on_kb_release(self, key):
        with self._lock:
            name = self.get_key_name(key)
            if not name:
                return
            if self._is_ctrl_name(name):
                self._ctrl_held = False
                self._pressed_modifiers.discard(name)
                if self._suppress_next_ctrl_release:
                    self._suppress_next_ctrl_release = False
                    return
            elif name in _MODIFIER_NAMES:
                self._pressed_modifiers.discard(name)

            if not self.is_recording or self.paused:
                return
            if self._is_esc_name(name):
                return
            if name == "space" and self._suppress_next_space_release:
                self._suppress_next_space_release = False
                return
            if self._in_secure_redaction and name not in ("enter", "return", "tab"):
                return
            self._append_locked("keyboard", f"Release {name}")

    def on_mouse_click(self, x, y, button, pressed):
        ctx = self._safe_point_context(x, y) if pressed else None
        with self._lock:
            if not self.is_recording or self.paused:
                return
            self._flush_pending_move_locked()
            bn = str(button).split(".")[-1].lower()
            if pressed:
                self._mouse_button_held = bn
                self._in_secure_redaction = False
                self._append_locked("mouse", f"click, {x},{y}, {bn}", context=ctx or None)
            else:
                self._mouse_button_held = None
                self._append_locked("mouse", f"release, {x},{y}, {bn}")
            self._last_move_pos = (x, y)
            self._last_move_mono = time.monotonic()

    def on_mouse_scroll(self, x, y, dx, dy):
        ctx = self._safe_point_context(x, y)
        with self._lock:
            if not self.is_recording or self.paused:
                return
            self._flush_pending_move_locked()
            self._append_locked("mouse", f"scroll, {x},{y}, {dx},{dy}", context=ctx or None)

    def on_mouse_move(self, x, y):
        with self._lock:
            if not self.is_recording or self.paused:
                return
            now_mono = time.monotonic()
            self.last_activity_mono = now_mono
            if self._mouse_button_held:
                if (now_mono - self._last_move_mono) < self._drag_min_interval_s:
                    return
                self._last_move_mono = now_mono
                self._last_move_pos = (x, y)
                self._pending_move = None
                self._append_locked("mouse", f"drag, {x},{y}, {self._mouse_button_held}")
                return

            # Compact non-drag moves: only emit if moved significantly AND after throttle window;
            # keep the latest position in _pending_move so clicks always have an accurate approach.
            if self._last_move_pos is not None:
                dist = math.hypot(x - self._last_move_pos[0], y - self._last_move_pos[1])
            else:
                dist = self._move_min_distance_px + 1.0
            dt = now_mono - self._last_move_mono
            if dt >= self._move_min_interval_s and dist >= self._move_min_distance_px:
                self._last_move_mono = now_mono
                self._last_move_pos = (x, y)
                self._pending_move = None
                self._append_locked("mouse", f"move, {x},{y}")
            else:
                self._pending_move = (x, y, datetime.now())


def main():
    """Main entry point - reads config from initial JSON on stdin, then records."""
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    log = logging.getLogger("recorder_worker")

    try:
        init_line = sys.stdin.readline()
        if not init_line:
            _send({"success": False, "error": "No init message received"})
            return
        config = json.loads(init_line.strip())
    except Exception as e:
        _send({"success": False, "error": f"Bad init message: {e}"})
        return

    action_id = config.get("action_id")
    action_title = config.get("action_title", "")
    recordings_dir = config.get("recordings_dir", ".")
    max_duration_s = float(config.get("max_duration_s", DEFAULT_MAX_DURATION_S))
    idle_timeout_s = float(config.get("idle_timeout_s", DEFAULT_IDLE_TIMEOUT_S))

    if action_title and action_id:
        recording_filename = f"{_slugify(action_title)}-{action_id}.json"
    elif action_title:
        recording_filename = f"{_slugify(action_title)}.json"
    else:
        ts = datetime.now().strftime("%Y%m%d%H%M%S")
        recording_filename = f"action-{action_id}-{ts}.json" if action_id else f"action-{ts}.json"

    Path(recordings_dir).mkdir(parents=True, exist_ok=True)
    try:
        from context_capture import MacContextProvider
        ctx_provider = MacContextProvider()
    except Exception:
        try:
            from distr.core.actions.context_capture import MacContextProvider
            ctx_provider = MacContextProvider()
        except Exception:
            ctx_provider = None
    session = RecordingSession(context_provider=ctx_provider)

    try:
        try:
            ix, iy = pynput_mouse.Controller().position
            session.add_initial_position(ix, iy)
        except Exception as e:
            _send({"success": False, "error": f"Cannot access mouse input: {e}"})
            return

        kb_listener = pynput_keyboard.Listener(
            on_press=session.on_kb_press,
            on_release=session.on_kb_release,
        )
        ms_listener = pynput_mouse.Listener(
            on_move=session.on_mouse_move,
            on_click=session.on_mouse_click,
            on_scroll=session.on_mouse_scroll,
        )
        kb_listener.start()
        ms_listener.start()

        _send({"success": True, "filename": recording_filename})

        started_mono = time.monotonic()
        auto_stopped_reason = None

        while session.is_recording:
            msg = _recv_nowait()
            if msg:
                cmd = msg.get("command")
                if cmd == "stop":
                    session.is_recording = False
                    break
                elif cmd == "pause":
                    paused = session.toggle_pause()
                    _send({"command": "pause_state", "paused": paused})

            now_mono = time.monotonic()
            if max_duration_s > 0 and (now_mono - started_mono) >= max_duration_s:
                auto_stopped_reason = "max_duration"
                session.is_recording = False
                break
            if (
                idle_timeout_s > 0
                and not session.paused
                and (now_mono - session.last_activity_mono) >= idle_timeout_s
            ):
                auto_stopped_reason = "idle_timeout"
                session.is_recording = False
                break

            time.sleep(0.05)

        try:
            kb_listener.stop()
            ms_listener.stop()
            time.sleep(0.1)
        except Exception:
            pass

        filepath = Path(recordings_dir) / recording_filename
        try:
            with session._lock:
                payload = dict(session.events)
            with open(filepath, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            resp = {
                "command": "saved",
                "filename": recording_filename,
                "filepath": str(filepath),
                "event_count": len(payload),
            }
            if auto_stopped_reason:
                resp["auto_stopped_reason"] = auto_stopped_reason
            _send(resp)
        except Exception as e:
            _send({"command": "save_error", "error": str(e)})

    except Exception as e:
        log.error("Recording error: %s", e, exc_info=True)
        _send({"success": False, "error": str(e)})


if __name__ == "__main__":
    main()

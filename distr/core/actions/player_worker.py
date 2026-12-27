#!/usr/bin/env python3
"""
Standalone playback worker - launched as a subprocess to avoid fork/spawn crashes.
Communicates with the parent via stdin (JSON commands) and stdout (JSON responses).
"""
import json
import logging
import select
import sys
import time
from datetime import datetime
from pynput import keyboard, mouse
from pynput.keyboard import Key, KeyCode

_KEY_MAP = {
    "shift": Key.shift, "shift_l": Key.shift_l, "shift_r": Key.shift_r,
    "ctrl": Key.ctrl, "ctrl_l": Key.ctrl_l, "ctrl_r": Key.ctrl_r,
    "alt": Key.alt, "alt_l": Key.alt_l, "alt_r": Key.alt_r,
    "cmd": Key.cmd, "command": Key.cmd,
    "enter": Key.enter, "space": Key.space, "backspace": Key.backspace,
    "tab": Key.tab, "esc": Key.esc, "escape": Key.esc,
    "up": Key.up, "down": Key.down, "left": Key.left, "right": Key.right,
    "delete": Key.delete, "home": Key.home, "end": Key.end,
    "page_up": Key.page_up, "page_down": Key.page_down,
    "caps_lock": Key.caps_lock, "option": Key.alt,
    "f1": Key.f1, "f2": Key.f2, "f3": Key.f3, "f4": Key.f4,
    "f5": Key.f5, "f6": Key.f6, "f7": Key.f7, "f8": Key.f8,
    "f9": Key.f9, "f10": Key.f10, "f11": Key.f11, "f12": Key.f12,
}


def _send(msg):
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def _recv_nowait():
    if select.select([sys.stdin], [], [], 0)[0]:
        line = sys.stdin.readline()
        if line:
            try:
                return json.loads(line.strip())
            except (json.JSONDecodeError, ValueError):
                pass
    return None


def _recv_blocking(timeout=0.05):
    """Blocking read with timeout; returns None on timeout."""
    if select.select([sys.stdin], [], [], max(0.0, timeout))[0]:
        line = sys.stdin.readline()
        if line:
            try:
                return json.loads(line.strip())
            except (json.JSONDecodeError, ValueError):
                pass
    return None


def get_key(key_string):
    if len(key_string) == 1:
        return key_string
    v = _KEY_MAP.get(key_string.lower())
    if v:
        return v
    try:
        return KeyCode.from_char(key_string)
    except (ValueError, TypeError):
        return None


def _release_all(kc, mc, pressed_keys, pressed_buttons):
    """Release any held keys and mouse buttons so nothing is ever left stuck."""
    for k in list(pressed_keys):
        try:
            kc.release(k)
        except Exception:
            pass
    pressed_keys.clear()
    for btn in list(pressed_buttons):
        try:
            mc.release(btn)
        except Exception:
            pass
    pressed_buttons.clear()


def _handle_mouse(mc, details, play_sticky, pressed_buttons):
    try:
        parts = details.split(", ")
        if len(parts) < 2:
            return
        action = parts[0].strip()
        if play_sticky and action in ("move", "initial_position"):
            return
        coords = parts[1].split(",")
        if len(coords) < 2:
            return
        x, y = int(float(coords[0])), int(float(coords[1]))
        if action in ("move", "initial_position"):
            mc.position = (x, y)
        elif action == "click":
            mc.position = (x, y)
            if len(parts) >= 3:
                btn = getattr(mouse.Button, parts[2].strip(), None)
                if btn:
                    mc.press(btn)
                    pressed_buttons.add(btn)
        elif action == "release":
            mc.position = (x, y)
            if len(parts) >= 3:
                btn = getattr(mouse.Button, parts[2].strip(), None)
                if btn:
                    mc.release(btn)
                    pressed_buttons.discard(btn)
        elif action in ("double_click", "double click"):
            mc.position = (x, y)
            if len(parts) >= 3:
                btn = getattr(mouse.Button, parts[2].strip(), None)
                if btn:
                    mc.click(btn, 2)
        elif action == "drag":
            mc.position = (x, y)
        elif action == "scroll":
            mc.position = (x, y)
            if len(parts) >= 3:
                deltas = parts[2].split(",")
                if len(deltas) >= 2:
                    dx, dy = int(float(deltas[0])), int(float(deltas[1]))
                    mc.scroll(dx, dy)
    except Exception as e:
        logging.getLogger("player_worker").error("Mouse event error: %s", e)


def _handle_keyboard(kc, details, pressed_keys):
    try:
        if details.startswith("Press "):
            k = get_key(details[6:].strip())
            if k:
                kc.press(k)
                pressed_keys.add(k)
        elif details.startswith("Release "):
            k = get_key(details[8:].strip())
            if k:
                kc.release(k)
                pressed_keys.discard(k)
        else:
            for ch in details:
                if ch.isupper() or ch in '!@#$%^&*()_+{}|:"<>?':
                    with kc.pressed(Key.shift):
                        kc.press(ch.lower())
                        kc.release(ch.lower())
                else:
                    kc.press(ch)
                    kc.release(ch)
                time.sleep(0.01)
    except Exception as e:
        logging.getLogger("player_worker").error("Keyboard event error: %s", e)


def _wait_or_command(sleep_s: float) -> dict | None:
    """Sleep up to sleep_s seconds, waking immediately if a command arrives on stdin."""
    if sleep_s <= 0:
        return _recv_nowait()
    deadline = time.monotonic() + sleep_s
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        msg = _recv_blocking(min(remaining, 0.05))
        if msg is not None:
            return msg


def _execute_semantic_step(step_dict: dict, kc, mc, pressed_keys, pressed_buttons, speed: float = 1.0) -> str:
    """Execute a single compiled SemanticStep using 3-tier self-healing resolution.

    Returns 'ok', 'paused_for_secret', or 'skipped'.
    """
    kind = str(step_dict.get("kind") or "").lower()
    params = step_dict.get("params") or {}
    ctx = step_dict.get("context") or {}

    if kind == "prompt_secret":
        return "paused_for_secret"

    if kind == "wait":
        secs = max(0.0, float(params.get("seconds") or 0.0)) / max(0.1, speed)
        if secs > 0:
            ctrl = _wait_or_command(secs)
            if ctrl is not None and ctrl.get("command") == "stop":
                return "stop"
        return "ok"

    if kind == "focus_app":
        app_name = str(params.get("app") or ctx.get("app") or "").strip()
        if app_name:
            try:
                from distr.core.actions.desktop import open_app
                open_app(app_name)
                time.sleep(0.15)
            except Exception as exc:
                logging.getLogger("player_worker").debug("focus_app(%s) skipped: %s", app_name, exc)
        return "ok"

    if kind in ("click", "double_click", "scroll"):
        try:
            from distr.core.actions.compiler import SemanticStep
            from distr.core.actions.self_healing import resolve_step_target
            step_obj = SemanticStep(
                index=int(step_dict.get("index") or 1),
                kind=kind,
                summary=str(step_dict.get("summary") or ""),
                params=dict(params),
                context=dict(ctx),
            )
            resolved = resolve_step_target(step_obj)
            x = resolved.x if resolved is not None else int(params.get("x", 0))
            y = resolved.y if resolved is not None else int(params.get("y", 0))
        except Exception:
            x, y = int(params.get("x", 0)), int(params.get("y", 0))

        mc.position = (x, y)
        if kind == "click":
            btn = getattr(mouse.Button, str(params.get("button") or "left"), mouse.Button.left)
            mc.click(btn, 1)
        elif kind == "double_click":
            btn = getattr(mouse.Button, str(params.get("button") or "left"), mouse.Button.left)
            mc.click(btn, 2)
        elif kind == "scroll":
            mc.scroll(int(params.get("dx") or 0), int(params.get("dy") or 0))
        return "ok"

    if kind == "drag":
        sx, sy = int(params.get("from_x", 0)), int(params.get("from_y", 0))
        ex, ey = int(params.get("to_x", 0)), int(params.get("to_y", 0))
        btn = getattr(mouse.Button, str(params.get("button") or "left"), mouse.Button.left)
        mc.position = (sx, sy)
        mc.press(btn)
        pressed_buttons.add(btn)
        time.sleep(0.05)
        mc.position = (ex, ey)
        time.sleep(0.05)
        mc.release(btn)
        pressed_buttons.discard(btn)
        return "ok"

    if kind == "type":
        text = str(params.get("text") or "")
        _handle_keyboard(kc, text, pressed_keys)
        return "ok"

    if kind == "hotkey":
        keys = [str(k) for k in (params.get("keys") or []) if str(k)]
        resolved_keys = [get_key(k) for k in keys]
        resolved_keys = [k for k in resolved_keys if k is not None]
        if resolved_keys:
            mods = resolved_keys[:-1]
            main_key = resolved_keys[-1]
            for m in mods:
                kc.press(m)
                pressed_keys.add(m)
            kc.press(main_key)
            pressed_keys.add(main_key)
            time.sleep(0.02)
            kc.release(main_key)
            pressed_keys.discard(main_key)
            for m in reversed(mods):
                kc.release(m)
                pressed_keys.discard(m)
        return "ok"

    return "skipped"


def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    log = logging.getLogger("player_worker")

    try:
        init_line = sys.stdin.readline()
        if not init_line:
            _send({"status": "error", "error": "No init message"})
            return
        config = json.loads(init_line.strip())
    except Exception as e:
        _send({"status": "error", "error": f"Bad init: {e}"})
        return

    file_path = config.get("file_path")
    play_sticky = bool(config.get("play_sticky", False))
    speed = max(0.1, float(config.get("speed", 1.0)))
    semantic_mode = bool(config.get("semantic_mode", True))

    try:
        mc = mouse.Controller()
        kc = keyboard.Controller()
    except Exception as e:
        _send({"status": "error", "error": f"Controller init failed: {e}"})
        return

    # Check for edited/compiled .steps.json sidecar when semantic_mode is enabled
    from pathlib import Path as _Path
    semantic_steps = None
    if semantic_mode and file_path:
        sidecar = _Path(file_path).with_suffix(".steps.json")
        if sidecar.is_file():
            try:
                sidecar_data = json.loads(sidecar.read_text(encoding="utf-8"))
                if isinstance(sidecar_data, dict) and isinstance(sidecar_data.get("steps"), list):
                    semantic_steps = sidecar_data["steps"]
            except Exception as exc:
                log.debug("Could not load semantic steps sidecar: %s", exc)

    action_data = None
    if semantic_steps is None:
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                action_data = json.load(f)
        except Exception as e:
            _send({"status": "error", "error": f"Cannot load file: {e}"})
            return

    _send({"status": "started", "mode": "semantic" if semantic_steps is not None else "raw"})

    pressed_keys = set()
    pressed_buttons = set()
    last_event_time = datetime.now()

    def _handle_control_msg(msg) -> str:
        """Process a control message. Returns 'stop', 'resumed', or 'ok'."""
        nonlocal last_event_time
        cmd = msg.get("command")
        if cmd == "stop":
            return "stop"
        if cmd == "pause":
            _send({"command": "pause_state", "paused": True})
            while True:
                rmsg = _recv_blocking(0.1)
                if rmsg:
                    rc = rmsg.get("command")
                    if rc == "resume":
                        last_event_time = datetime.now()
                        _send({"command": "pause_state", "paused": False})
                        return "resumed"
                    elif rc == "stop":
                        return "stop"
        return "ok"

    try:
        if semantic_steps is not None:
            for step_dict in semantic_steps:
                msg = _recv_nowait()
                while msg:
                    res = _handle_control_msg(msg)
                    if res == "stop":
                        _send({"status": "stopped"})
                        return
                    msg = _recv_nowait()
                outcome = _execute_semantic_step(step_dict, kc, mc, pressed_keys, pressed_buttons, speed=speed)
                if outcome == "stop":
                    _send({"status": "stopped"})
                    return
                if outcome == "paused_for_secret":
                    _send({"command": "pause_state", "paused": True, "reason": "secret_field"})
                    res = _handle_control_msg({"command": "pause"})
                    if res == "stop":
                        _send({"status": "stopped"})
                        return
                time.sleep(0.03 / speed)
            _send({"status": "completed"})
            return

        sorted_events = sorted(action_data.items(), key=lambda x: int(x[0]))

        for _key, event in sorted_events:
            # Drain any pending commands before sleeping
            msg = _recv_nowait()
            while msg:
                res = _handle_control_msg(msg)
                if res == "stop":
                    _send({"status": "stopped"})
                    return
                msg = _recv_nowait()

            # Interruptible timing wait
            if not play_sticky:
                td = float(event.get("time_since_last_event", "0")) / speed
                elapsed = (datetime.now() - last_event_time).total_seconds()
                sleep_t = max(0.0, td - elapsed)
                if sleep_t > 0:
                    ctrl = _wait_or_command(sleep_t)
                    if ctrl is not None:
                        res = _handle_control_msg(ctrl)
                        if res == "stop":
                            _send({"status": "stopped"})
                            return

            etype = event.get("type")
            details = event.get("details", "")
            if etype == "mouse":
                _handle_mouse(mc, details, play_sticky, pressed_buttons)
            elif etype == "keyboard":
                _handle_keyboard(kc, details, pressed_keys)

            last_event_time = datetime.now()

        _send({"status": "completed"})

    except Exception as e:
        log.error("Playback error: %s", e, exc_info=True)
        _send({"status": "error", "error": str(e)})
    finally:
        _release_all(kc, mc, pressed_keys, pressed_buttons)


if __name__ == "__main__":
    main()

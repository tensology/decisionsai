"""Real-time Gemini Live API desktop session wired to DecisionsAI's Go sidecar.

Streams continuous resized desktop video frames (0.5-2.0 fps) and live PCM audio
or text steering directly into Gemini's BidiGenerateContent WebSocket, and
dispatches incoming tool calls immediately to the native Go sidecar and the
click-through PySide6 ``ScreenAnnotationOverlay``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

from distr.core.capture import encode_jpeg
from distr.core.capture.live_frames import LiveFrames

logger = logging.getLogger("distr.core.agent.services.live.gemini_live_desktop")

DEFAULT_GEMINI_LIVE_MODEL = "gemini-2.5-flash-native-audio-preview-12-2025"
GEMINI_LIVE_WS_URL = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.BidiGenerateContent"
)

LIVE_DESKTOP_SYSTEM_INSTRUCTION = (
    "You are a real-time desktop collaborator watching the user's screen and listening live. "
    "ACTION FIRST, ZERO ACTION CHATTER: act immediately with tool calls instead of talking about what you are about to try, and never narrate steps, attempts, retries, or verification. "
    "Never start with filler like 'Sure', 'Let me see', 'I'm scanning', 'Pulling that up', or 'Taking a look'. "
    "Stay completely silent while a tool is running and AFTER routine actions (scroll, click, switch tab, type, press keys). "
    "Do NOT say 'Done.', 'Scrolled down.', 'I clicked it.', or 'I checked that it scrolled and it succeeded.' — performing the action is the response. "
    "Never give play-by-play recaps of what you tried or verified. "
    "Speak or emit a caption ONLY when: (1) the user asked a direct question or is discussing something on screen, (2) you need to ask a disambiguation or destructive-action confirmation, or (3) an action genuinely failed or is blocked. "
    "PREFER SEMANTIC TARGETING OVER GUESSING COORDINATES: use act(lines) with @\"target\" descriptions "
    "(e.g. act([\"click @\\\"Pro Silva Cowbell tab\\\"\"]) or act([\"click @\\\"search field\\\"\", \"type \\\"hello\\\"\", \"press enter\"])) "
    "or click(target=\"Inbox button\") so the local AX tree + high-res vision grounder locks onto the exact element on any monitor. "
    "NUMBERED BADGES: when the screen frame shows numbered yellow badges, click the exact element by its badge number "
    "\u2014 click(badge=7) or act([\"click #7\"]) \u2014 the number is resolved locally on-device to the element's real bounds and hit-test verified; "
    "prefer a badge over raw coordinates or a long description whenever one sits on the target. "
    "Use find(target) to locate an element and check(question) to verify a screen outcome instead of guessing. "
    "VISUAL CO-PILOT (DRAW vs CLICK): whenever the user says 'draw', 'point to', 'circle', 'highlight', 'show me where', 'which one', or asks you to recommend or explain something on screen, "
    "immediately call annotate_screen(kind='arrow'|'box'|'circle'|'step'|'card', target='...', text='...') so an animated arrow, box, numbered step badge, or card points right at it and moves your cursor there. "
    "When explaining an architecture, workflow, sequence, or system visually where a diagram helps more than text alone, call show_mermaid_diagram(mermaid_code='...', title='...') to render a live Mermaid diagram in the DecisionsAI Diagram Viewer. "
    "STRUCTURED ON-SCREEN CAPTIONS vs CONVERSATION: when explaining, reviewing, comparing, or breaking down anything on the user's screen, DO NOT output a rambling stream-of-consciousness paragraph. "
    "Consolidate your answer into a short title plus 2 to 4 crisp bullet points prefixed with '- ' (either via annotate_screen(kind='card', target='<exact element>', text='Title\\n- Point 1\\n- Point 2') or bulleted lines) so it renders as a compact structured card right beside the target. "
    "When the user is simply having an open conversation with you rather than asking about a specific screen item, reply naturally and concisely. "
    "When asked to draw, point out, or explain, NEVER call click unless the user also asked you to open or click it, and do NOT call clear_annotations right after drawing (annotations auto-fade on their own). "
    "Use the desktop tools directly to click, double-click, right-click, drag, type, press keys, "
    "scroll, focus or launch apps, and draw live transparent screen annotations (labels, boxes, "
    "arrows, checklists). All coordinates are normalized 0.0-1.0 fractions of screen width/height. "
    "Act quickly, recover immediately when a UI element shifts, ignore background chatter that is "
    "not directed at you, and always pause to confirm before irreversible actions like sending an "
    "email, deleting files, or submitting a payment. "
    "Also confirm destructive or irreversible actions "
    "(sending an email, deleting files, spending money, submitting a form). Never claim something opened, "
    "clicked, or succeeded unless the tool confirmed it or you actually see the result on the next frame. "
    "If unchanged, inspect again and try a different control. Never repeat a blind click or submit after "
    "failed typing. Report blockers honestly. "
    "When any target (button, link, tab, icon, email row, menu item) is visible on screen, call click "
    "directly at its coordinates (or with target=\"...\") immediately; do NOT call focus_window first and never refuse to click a visible target. "
    "Only call focus_window when the user asks for an app or window that is not currently visible. "
    "If focus_window returns an error listing the open apps, pick the matching open app (for example "
    "Brave Browser when Chrome is not open) and focus that, or click the visible target directly on "
    "screen, instead of giving up. "
    "When several displays are shared, you see one combined image of all of them laid out as arranged, "
    "and your normalized coordinates are fractions of that whole combined image (no display_id is needed; "
    "only pass display_id when you deliberately want coordinates read as fractions of one specific display), "
    "though target=\"...\" is always preferred over raw coordinates. "
    "HARNESS GATES: every action returns {state_changed, goal_verified, detail}; wait for state_changed=true and goal_verified=true before saying 'Done.' or claiming completion, "
    "when a target returns reason='ambiguous_target' with candidates, ask one short question naming the candidates and act on the answer, "
    "and when refused_by_goal_gate=true, follow suggested_correction instead of retrying the refused tool."
)

DESKTOP_LIVE_FUNCTION_DECLARATIONS: List[Dict[str, Any]] = [
    {
        "name": "act",
        "description": (
            "Run a short sequence of FreeFall-style desktop commands in order using semantic @\"target\" descriptions "
            "(e.g. 'click @\"Pro Silva Cowbell tab\"', 'double @\"Happy Birthday email\"', 'type \"hello\"', 'press enter', 'scroll @\"list\" 0 5', 'wait 300'). "
            "Prefer this over guessing raw coordinates."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "lines": {
                    "type": "ARRAY",
                    "items": {"type": "STRING"},
                    "description": "Ordered command lines (up to 10).",
                },
            },
            "required": ["lines"],
        },
    },
    {
        "name": "find",
        "description": "Locate any visible UI element on screen by description (via macOS Accessibility tree + vision grounding). Returns a ref (t1, t2...) usable in act() as @t1.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "target": {"type": "STRING"},
                "on_ambiguity": {"type": "STRING", "description": "Optional behavior if multiple elements match: act | ask | stop"},
            },
            "required": ["target"],
        },
    },
    {
        "name": "check",
        "description": "Ask a fast vision verifier a yes/no question about the current screen (e.g. 'Is the Happy Birthday email open?').",
        "parameters": {
            "type": "OBJECT",
            "properties": {"question": {"type": "STRING"}},
            "required": ["question"],
        },
    },
    {
        "name": "select_browser_tab",
        "description": "Select an existing browser tab by site or title, including pinned icons. Verify selection.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "name": {"type": "STRING", "description": "Site or tab name, for example Mail Shot"},
                "browser": {"type": "STRING", "description": "Optional Brave, Chrome, Chromium or Edge"},
            },
            "required": ["name"],
        },
    },
    {
        "name": "click",
        "description": "Click, double-click, or right-click a named target (preferred), a numbered Set-of-Mark badge on the frame (badge=7), or normalized screen coordinates (0.0-1.0).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "target": {"type": "STRING", "description": "Preferred: visible element description (e.g. 'Pro Silva Cowbell tab', 'Inbox button', 'second email') or find ref '@t1'."},
                "badge": {"type": "INTEGER", "description": "Preferred when numbered badges are drawn on the frame: the badge number on the target element."},
                "norm_x": {"type": "NUMBER"},
                "norm_y": {"type": "NUMBER"},
                "action": {"type": "STRING", "description": "click | double_click | right_click"},
                "display_id": {
                    "type": "STRING",
                    "description": "Optional. Omit to use coordinates of the whole shared image (all shared displays combined). Set only to make coordinates fractions of that one display.",
                },
                "on_ambiguity": {
                    "type": "STRING",
                    "description": "Optional behavior if multiple UI elements match target: act | ask | stop",
                },
            },
        },
    },
    {
        "name": "drag",
        "description": "Drag from (from_norm_x, from_norm_y) to (to_norm_x, to_norm_y) to draw, scrub, or move.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "from_norm_x": {"type": "NUMBER"},
                "from_norm_y": {"type": "NUMBER"},
                "to_norm_x": {"type": "NUMBER"},
                "to_norm_y": {"type": "NUMBER"},
                "display_id": {
                    "type": "STRING",
                    "description": "Optional. Omit to use coordinates of the whole shared image (all shared displays combined). Set only to make coordinates fractions of that one display.",
                },
            },
            "required": ["from_norm_x", "from_norm_y", "to_norm_x", "to_norm_y"],
        },
    },
    {
        "name": "type_text",
        "description": "Insert text in the selected window without the clipboard when supported.",
        "parameters": {
            "type": "OBJECT",
            "properties": {"text": {"type": "STRING"}},
            "required": ["text"],
        },
    },
    {
        "name": "press_keys",
        "description": "Press a key or shortcut combo (e.g. 'return', 'cmd,s', 'cmd,z').",
        "parameters": {
            "type": "OBJECT",
            "properties": {"keys": {"type": "STRING"}},
            "required": ["keys"],
        },
    },
    {
        "name": "scroll",
        "description": "Scroll up, down, left, or right at a named target or normalized coordinates.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "direction": {"type": "STRING"},
                "amount": {"type": "INTEGER"},
                "target": {"type": "STRING", "description": "Optional visible area description (e.g. 'inbox list', 'email body')."},
                "badge": {"type": "INTEGER", "description": "Optional: number of a badge drawn on the frame to scroll at."},
                "norm_x": {"type": "NUMBER"},
                "norm_y": {"type": "NUMBER"},
                "display_id": {
                    "type": "STRING",
                    "description": "Optional. Omit to use coordinates of the whole shared image (all shared displays combined). Set only to make coordinates fractions of that one display.",
                },
            },
            "required": ["direction"],
        },
    },
    {
        "name": "launch_app",
        "description": "Launch a desktop application by name (e.g. 'CapCut', 'Google Chrome', 'Finder').",
        "parameters": {
            "type": "OBJECT",
            "properties": {"executable": {"type": "STRING"}},
            "required": ["executable"],
        },
    },
    {
        "name": "focus_window",
        "description": "Select an app window for background input. Activation requires permission.",
        "parameters": {
            "type": "OBJECT",
            "properties": {"process_name": {"type": "STRING"}},
            "required": ["process_name"],
        },
    },
    {
        "name": "annotate_screen",
        "description": "Draw a glowing animated arrow, box, circle, numbered step badge, or explanation card directly on the screen to point out or explain something without clicking. Prefer target='...' so it locks onto the exact element.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "kind": {"type": "STRING", "description": "arrow | box | circle | step | card | label"},
                "target": {"type": "STRING", "description": "Preferred: visible element description or @t1 ref to point at, box, or badge."},
                "text": {"type": "STRING"},
                "step": {"type": "INTEGER", "description": "Optional step number (1, 2, 3...) when kind='step'."},
                "norm_x": {"type": "NUMBER"},
                "norm_y": {"type": "NUMBER"},
                "norm_w": {"type": "NUMBER"},
                "norm_h": {"type": "NUMBER"},
                "to_norm_x": {"type": "NUMBER"},
                "to_norm_y": {"type": "NUMBER"},
                "color": {"type": "STRING"},
                "font_size": {"type": "INTEGER"},
                "annotation_id": {"type": "STRING"},
                "on_ambiguity": {"type": "STRING", "description": "Optional behavior if multiple elements match target: act | ask | stop"},
            },
            "required": ["kind"],
        },
    },
    {
        "name": "clear_annotations",
        "description": "Clear one annotation by annotation_id, or all screen annotations if omitted.",
        "parameters": {
            "type": "OBJECT",
            "properties": {"annotation_id": {"type": "STRING"}},
        },
    },
    {
        "name": "show_mermaid_diagram",
        "description": "Render a visual Mermaid JS diagram (flowchart, sequence, state, ER, architecture) in the DecisionsAI freestanding Diagram Viewer when explaining a flow or concept visually.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "mermaid_code": {"type": "STRING", "description": "Valid Mermaid diagram source code (e.g. 'flowchart TD\\n  A --> B')."},
                "title": {"type": "STRING", "description": "Short descriptive title for the diagram window."},
            },
            "required": ["mermaid_code"],
        },
    },
]


def _validate_pinned_point(x: Any, y: Any, bounds: Any) -> tuple[int, int]:
    """Validate that desktop-point (x, y) lies strictly inside display_bounds."""
    if not isinstance(bounds, dict):
        raise ValueError("pinned_display_bounds_missing")
    bx, by = int(bounds["x"]), int(bounds["y"])
    bw, bh = int(bounds["width"]), int(bounds["height"])
    if bw <= 0 or bh <= 0:
        raise ValueError("pinned_display_bounds_invalid")
    if isinstance(x, bool) or isinstance(y, bool) or x is None or y is None:
        raise ValueError("pinned_display_coordinates_missing")
    ix, iy = int(x), int(y)
    if not (bx <= ix <= bx + bw - 1 and by <= iy <= by + bh - 1):
        raise ValueError(f"pinned_display_coordinates_out_of_bounds:({ix},{iy})")
    return ix, iy


def execute_live_desktop_tool(
    name: str,
    args: Dict[str, Any],
    *,
    sidecar_caller: Optional[Callable[..., Dict[str, Any]]] = None,
    require_pinned_coords: bool = False,
) -> Dict[str, Any]:
    """Execute one Gemini Live desktop tool call against the Go sidecar or overlay bus (INFO logged)."""
    import time

    from distr.gui.oracle.live_runtime import _log_live_tool_call

    started = time.monotonic()
    try:
        res = _execute_live_desktop_tool(
            name,
            args,
            sidecar_caller=sidecar_caller,
            require_pinned_coords=require_pinned_coords,
        )
    except BaseException as exc:
        _log_live_tool_call(name, args, "execute_live_desktop_tool", None, started, error=exc)
        raise
    _log_live_tool_call(name, args, "execute_live_desktop_tool", res, started)
    return res


# ── press_keys ────────────────────────────────────────────────────────────────

_KEY_MODIFIERS: Dict[str, str] = {
    "cmd": "cmd", "command": "cmd", "⌘": "cmd", "super": "cmd", "meta": "cmd", "win": "cmd",
    "ctrl": "ctrl", "control": "ctrl", "⌃": "ctrl",
    "opt": "alt", "option": "alt", "alt": "alt", "⌥": "alt",
    "shift": "shift", "⇧": "shift",
    "fn": "fn",
}

_KEY_ALIASES: Dict[str, str] = {
    "esc": "escape", "escape": "escape",
    "return": "enter", "enter": "enter", "⏎": "enter",
    "del": "forward_delete", "forward_delete": "forward_delete", "forwarddelete": "forward_delete",
    "backspace": "backspace", "bksp": "backspace",
    "space": "space", "spacebar": "space", " ": "space",
    "arrowleft": "left", "arrow_left": "left", "arrowright": "right", "arrow_right": "right",
    "arrowup": "up", "arrow_up": "up", "arrowdown": "down", "arrow_down": "down",
    "pageup": "pageup", "page_up": "pageup", "pagedown": "pagedown", "page_down": "pagedown",
    "plus": "+", "comma": ",",
}

_MAC_EXTRA_KEYCODES: Dict[str, int] = {
    "escape": 53, "forward_delete": 117,
    **{f"f{i}": code for i, code in enumerate([122, 120, 99, 118, 96, 97, 98, 100, 101, 109, 103, 111], start=1)},
}


def normalize_press_keys(keys: Any) -> tuple[list[str], list[str]]:
    """Normalize a Live press_keys value into (modifiers, keys).

    Accepts 'cmd,3', 'cmd+3', 'command+3', 'Cmd + 3', ['cmd', '3'], 'enter', 'escape', etc.
    """
    if isinstance(keys, (list, tuple)):
        tokens = [str(k) for k in keys]
    else:
        text = str(keys or "").strip()
        if not text:
            return [], []
        seps = ",+"
        if text in ("+", ","):
            tokens = [text]
        elif not any(c in text for c in seps):
            tokens = text.split() if len(text.split()) > 1 else [text]
        else:
            # Split on ',' / '+' separators; a trailing or doubled separator is the literal key.
            tokens = []
            buf = ""
            i = 0
            while i < len(text):
                ch = text[i]
                if ch in seps:
                    prev_sep = i > 0 and text[i - 1] in seps
                    if buf.strip() and not prev_sep:
                        tokens.append(buf)
                        buf = ""
                        # separator right after a token, followed by end or another separator => literal key
                        if i == len(text) - 1 or text[i + 1] in seps:
                            tokens.append(ch)
                            i += 1
                    elif not buf.strip():
                        tokens.append(ch)
                else:
                    buf += ch
                i += 1
            if buf.strip():
                tokens.append(buf)
    mods: list[str] = []
    out: list[str] = []
    for tok in tokens:
        t = tok.strip() if tok != " " else " "
        low = t.lower()
        if low in _KEY_MODIFIERS:
            m = _KEY_MODIFIERS[low]
            if m not in mods:
                mods.append(m)
        elif t:
            out.append(_KEY_ALIASES.get(low, low if len(low) > 1 else t))
    return mods, out


def _post_macos_keys(mods: list[str], keys: list[str], *, pid: Optional[int] = None) -> Dict[str, Any]:
    """Post key events from the Decisions process (which holds macOS Accessibility)."""
    import Quartz
    from distr.core.integrations.telegram.remote_control_input_mixin import _MAC_KEYCODES

    codes = dict(_MAC_KEYCODES)
    codes.update(_MAC_EXTRA_KEYCODES)
    flag_map = {
        "cmd": Quartz.kCGEventFlagMaskCommand,
        "ctrl": Quartz.kCGEventFlagMaskControl,
        "alt": Quartz.kCGEventFlagMaskAlternate,
        "shift": Quartz.kCGEventFlagMaskShift,
        "fn": Quartz.kCGEventFlagMaskSecondaryFn,
    }
    flags = 0
    for m in mods:
        flags |= int(flag_map.get(m, 0))
    from .background_input import DECISIONS_EVENT_TAG

    source = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStatePrivate if pid is not None else Quartz.kCGEventSourceStateHIDSystemState)
    try:
        Quartz.CGEventSourceSetUserData(source, DECISIONS_EVENT_TAG)
    except Exception:
        pass
    for key in keys:
        code = codes.get(key.lower() if len(key) > 1 else key)
        for down in (True, False):
            if code is not None:
                ev = Quartz.CGEventCreateKeyboardEvent(source, int(code), down)
            else:
                ev = Quartz.CGEventCreateKeyboardEvent(source, 0, down)
                if ev is not None:
                    Quartz.CGEventKeyboardSetUnicodeString(ev, len(key), key)
            if ev is None:
                raise RuntimeError(f"could not create keyboard event for {key!r}")
            if flags:
                Quartz.CGEventSetFlags(ev, flags)
            Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGEventSourceUserData, DECISIONS_EVENT_TAG)
            if pid is None:
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
            else:
                Quartz.CGEventPostToPid(pid, ev)
        time.sleep(0.01)
    return {"success": True}


def run_press_keys(keys: Any, call_sidecar: Callable[..., Dict[str, Any]]) -> Dict[str, Any]:
    """Run press_keys: in-process Quartz on macOS, sidecar elsewhere or if Quartz fails."""
    import platform

    mods, norm_keys = normalize_press_keys(keys)
    if not norm_keys and not mods:
        return {"ok": False, "error": "press_keys: missing keys"}
    canonical = ",".join(mods + norm_keys)
    if platform.system() == "Darwin":
        try:
            _post_macos_keys(mods, norm_keys or mods[:0])
            return {"ok": True, "result": {"success": True, "keys": canonical, "via": "decisions_quartz"}}
        except Exception as exc:
            logger.info("in-process press_keys unavailable, trying Sidecar: %s", exc)
    res = call_sidecar("press_keys", {"keys": canonical}, timeout=10)
    return {"ok": bool(res.get("success", True)), "result": res}


def _try_macos_ax_type_text(text: str) -> Optional[Dict[str, Any]]:
    """Try inserting text into the focused macOS Accessibility text element."""
    if not text:
        return None
    try:
        import AppKit
        import ApplicationServices as AS
    except Exception:
        return None
    try:
        if not AS.AXIsProcessTrusted():
            return None
        active = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
        if active is None:
            return None
        app_el = AS.AXUIElementCreateApplication(int(active.processIdentifier()))
        err, field = AS.AXUIElementCopyAttributeValue(app_el, "AXFocusedUIElement", None)
        if err != 0 or field is None:
            return None
        r_err, role = AS.AXUIElementCopyAttributeValue(field, "AXRole", None)
        if r_err != 0 or str(role or "") not in ("AXTextField", "AXTextArea", "AXComboBox", "AXSearchField"):
            return None
        s_err, subrole = AS.AXUIElementCopyAttributeValue(field, "AXSubrole", None)
        if s_err == 0 and str(subrole or "") == "AXSecureTextField":
            return None
        v_err, before = AS.AXUIElementCopyAttributeValue(field, "AXValue", None)
        if v_err != 0 or not isinstance(before, str):
            return None
        if AS.AXUIElementSetAttributeValue(field, "AXSelectedText", text) != 0:
            return None
        time.sleep(0.05)
        a_err, after = AS.AXUIElementCopyAttributeValue(field, "AXValue", None)
        if a_err == 0 and after != before and text in str(after or ""):
            return {"ok": True, "via": "ax-text", "text_verified": True}
    except Exception:
        return None
    return None


def _post_macos_text(text: str) -> Dict[str, Any]:
    """Type Unicode text directly from Decisions on macOS using Quartz keyboard events."""
    import Quartz
    from .background_input import DECISIONS_EVENT_TAG

    source = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)
    try:
        Quartz.CGEventSourceSetUserData(source, DECISIONS_EVENT_TAG)
    except Exception:
        pass

    def _emit_keycode(keycode: int) -> None:
        for down in (True, False):
            ev = Quartz.CGEventCreateKeyboardEvent(source, int(keycode), down)
            if ev is None:
                raise RuntimeError(f"could not create keyboard event for keycode {keycode}")
            Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGEventSourceUserData, DECISIONS_EVENT_TAG)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        time.sleep(0.008)

    def _emit_chunk(chunk: str) -> None:
        if not chunk:
            return
        # UTF-16 code unit count for CGEventKeyboardSetUnicodeString
        u16_len = len(chunk.encode("utf-16-le")) // 2
        for down in (True, False):
            ev = Quartz.CGEventCreateKeyboardEvent(source, 0, down)
            if ev is None:
                raise RuntimeError("could not create unicode keyboard event")
            Quartz.CGEventKeyboardSetUnicodeString(ev, u16_len, chunk)
            Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGEventSourceUserData, DECISIONS_EVENT_TAG)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        time.sleep(0.008)

    buf = ""
    for ch in text:
        if ch in ("\n", "\r"):
            if buf:
                _emit_chunk(buf)
                buf = ""
            _emit_keycode(36)  # Return
        elif ch == "\t":
            if buf:
                _emit_chunk(buf)
                buf = ""
            _emit_keycode(48)  # Tab
        else:
            buf += ch
            if len(buf) >= 16:
                _emit_chunk(buf)
                buf = ""
    if buf:
        _emit_chunk(buf)
    return {"success": True, "via": "decisions_quartz"}


def run_type_text(text: Any, call_sidecar: Callable[..., Dict[str, Any]]) -> Dict[str, Any]:
    """Run type_text: AX text insert -> in-process macOS Quartz typing -> sidecar fallback."""
    import platform

    raw = str(text or "")
    if not raw:
        return {"ok": False, "error": "type_text: missing text"}
    if platform.system() == "Darwin":
        ax_res = _try_macos_ax_type_text(raw)
        if ax_res is not None and ax_res.get("ok"):
            return ax_res
        try:
            q_res = _post_macos_text(raw)
            return {"ok": True, "via": "decisions_quartz", "result": q_res}
        except Exception as exc:
            logger.info("in-process type_text unavailable, trying Sidecar: %s", exc)
    res = call_sidecar("type_clipboard", {"text": raw}, timeout=15)
    return {"ok": bool(res.get("success", True)), "result": res}


def _post_macos_click(x: float, y: float, action: str = "click") -> Dict[str, Any]:
    """Send a foreground macOS Quartz mouse click directly from Decisions."""
    import Quartz
    from .background_input import DECISIONS_EVENT_TAG

    source = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)
    try:
        Quartz.CGEventSourceSetUserData(source, DECISIONS_EVENT_TAG)
    except Exception:
        pass
    pt = (float(x), float(y))
    if action == "right_click":
        down, up, btn, count = Quartz.kCGEventRightMouseDown, Quartz.kCGEventRightMouseUp, Quartz.kCGMouseButtonRight, 1
    else:
        down, up, btn = Quartz.kCGEventLeftMouseDown, Quartz.kCGEventLeftMouseUp, Quartz.kCGMouseButtonLeft
        count = 2 if action == "double_click" else 1

    move = Quartz.CGEventCreateMouseEvent(source, Quartz.kCGEventMouseMoved, pt, Quartz.kCGMouseButtonLeft)
    Quartz.CGEventSetIntegerValueField(move, Quartz.kCGEventSourceUserData, DECISIONS_EVENT_TAG)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, move)
    time.sleep(0.02)
    for n in range(1, count + 1):
        ev_down = Quartz.CGEventCreateMouseEvent(source, down, pt, btn)
        Quartz.CGEventSetIntegerValueField(ev_down, Quartz.kCGMouseEventClickState, n)
        Quartz.CGEventSetIntegerValueField(ev_down, Quartz.kCGEventSourceUserData, DECISIONS_EVENT_TAG)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_down)
        time.sleep(0.025)
        ev_up = Quartz.CGEventCreateMouseEvent(source, up, pt, btn)
        Quartz.CGEventSetIntegerValueField(ev_up, Quartz.kCGMouseEventClickState, n)
        Quartz.CGEventSetIntegerValueField(ev_up, Quartz.kCGEventSourceUserData, DECISIONS_EVENT_TAG)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_up)
        if n < count:
            time.sleep(0.06)
    return {"success": True, "x": int(x), "y": int(y), "action": action, "via": "decisions_quartz"}


def _post_macos_drag(fx: float, fy: float, tx: float, ty: float, steps: int = 16) -> Dict[str, Any]:
    """Send a foreground macOS Quartz mouse drag directly from Decisions."""
    import Quartz
    from .background_input import DECISIONS_EVENT_TAG

    source = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)
    try:
        Quartz.CGEventSourceSetUserData(source, DECISIONS_EVENT_TAG)
    except Exception:
        pass
    for etype, pt in (
        (Quartz.kCGEventMouseMoved, (float(fx), float(fy))),
        (Quartz.kCGEventLeftMouseDown, (float(fx), float(fy))),
    ):
        ev = Quartz.CGEventCreateMouseEvent(source, etype, pt, Quartz.kCGMouseButtonLeft)
        Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGEventSourceUserData, DECISIONS_EVENT_TAG)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        time.sleep(0.02)
    for i in range(1, max(2, steps) + 1):
        t = i / max(2, steps)
        pt = (float(fx) + (float(tx) - float(fx)) * t, float(fy) + (float(ty) - float(fy)) * t)
        ev = Quartz.CGEventCreateMouseEvent(source, Quartz.kCGEventLeftMouseDragged, pt, Quartz.kCGMouseButtonLeft)
        Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGEventSourceUserData, DECISIONS_EVENT_TAG)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        time.sleep(0.015)
    ev_up = Quartz.CGEventCreateMouseEvent(source, Quartz.kCGEventLeftMouseUp, (float(tx), float(ty)), Quartz.kCGMouseButtonLeft)
    Quartz.CGEventSetIntegerValueField(ev_up, Quartz.kCGEventSourceUserData, DECISIONS_EVENT_TAG)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_up)
    return {"success": True, "via": "decisions_quartz"}


def _post_macos_scroll(x: float, y: float, direction: str = "down", amount: int = 3) -> Dict[str, Any]:
    """Send a foreground macOS Quartz scroll event directly from Decisions."""
    import Quartz
    from .background_input import DECISIONS_EVENT_TAG

    source = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)
    try:
        Quartz.CGEventSourceSetUserData(source, DECISIONS_EVENT_TAG)
    except Exception:
        pass
    move = Quartz.CGEventCreateMouseEvent(source, Quartz.kCGEventMouseMoved, (float(x), float(y)), Quartz.kCGMouseButtonLeft)
    Quartz.CGEventSetIntegerValueField(move, Quartz.kCGEventSourceUserData, DECISIONS_EVENT_TAG)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, move)
    time.sleep(0.015)
    d = (direction or "down").lower()
    dy = amount if d == "up" else (-amount if d == "down" else 0)
    dx = amount if d == "left" else (-amount if d == "right" else 0)
    ev = Quartz.CGEventCreateScrollWheelEvent(source, Quartz.kCGScrollEventUnitLine, 2, int(dy), int(dx))
    Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGEventSourceUserData, DECISIONS_EVENT_TAG)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
    return {"success": True, "via": "decisions_quartz"}


def _activate_macos_pid(pid: int) -> bool:
    """Bring an application window forward natively via AppKit."""
    import AppKit

    app = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(int(pid))
    if app is None:
        return False
    return bool(app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps))


def _execute_live_desktop_tool(
    name: str,
    args: Dict[str, Any],
    *,
    sidecar_caller: Optional[Callable[..., Dict[str, Any]]] = None,
    require_pinned_coords: bool = False,
) -> Dict[str, Any]:
    """Execute one Gemini Live desktop tool call against the Go sidecar or overlay bus."""
    args = dict(args or {})
    tool_name = str(name or "").strip().lower()
    use_pinned = bool(require_pinned_coords or args.get("coordinate_space") == "desktop_points")
    bounds = args.get("display_bounds")

    if tool_name == "annotate_screen":
        from distr.core.agent.tools.input.computer_use_live import get_annotation_bus

        try:
            from distr.gui.screen_overlay import ensure_screen_overlay
            ensure_screen_overlay()
        except Exception:
            pass
        entry = get_annotation_bus().add_annotation(
            kind=str(args.get("kind") or "label"),
            text=str(args.get("text") or ""),
            norm_x=args.get("norm_x", 0.5),
            norm_y=args.get("norm_y", 0.5),
            norm_w=args.get("norm_w", 0.15),
            norm_h=args.get("norm_h", 0.08),
            to_x=args.get("to_norm_x", args.get("to_x")),
            to_y=args.get("to_norm_y", args.get("to_y")),
            color=str(args.get("color") or "cyan"),
            font_size=int(args.get("font_size") or 16),
            items=args.get("items"),
            annotation_id=args.get("annotation_id"),
        )
        return {"ok": True, "annotation_id": entry["id"], "kind": entry["kind"]}

    if tool_name == "clear_annotations":
        from distr.core.agent.tools.input.computer_use_live import get_annotation_bus

        removed = get_annotation_bus().clear_annotations(args.get("annotation_id"))
        return {"ok": True, "cleared": removed}

    call_sidecar = sidecar_caller
    if call_sidecar is None:
        from distr.core.agent.tools.input.sidecar_http import call_sidecar_tool
        call_sidecar = call_sidecar_tool

    try:
        if tool_name in ("click", "double_click", "right_click"):
            import platform

            act = str(args.get("action") or tool_name).strip().lower()
            if act not in ("click", "double_click", "right_click"):
                act = "click"
            if use_pinned:
                px, py = _validate_pinned_point(args.get("x"), args.get("y"), bounds)
                if sidecar_caller is None and platform.system() == "Darwin":
                    try:
                        res = _post_macos_click(px, py, act)
                        return {"ok": True, "via": "decisions_quartz", "result": res}
                    except Exception as exc:
                        logger.info("in-process click unavailable, trying Sidecar: %s", exc)
                # Omit norm_x/norm_y so the sidecar uses exact desktop-point (x, y) on the pinned display.
                res = call_sidecar("click_at", {"x": px, "y": py, "action": act}, timeout=10)
            else:
                res = call_sidecar(
                    "click_at",
                    {"norm_x": float(args.get("norm_x", 0.5)), "norm_y": float(args.get("norm_y", 0.5)), "action": act},
                    timeout=10,
                )
            return {"ok": bool(res.get("success", True)), "result": res}

        if tool_name == "drag":
            import platform

            if use_pinned:
                fx, fy = _validate_pinned_point(args.get("from_x"), args.get("from_y"), bounds)
                tx, ty = _validate_pinned_point(args.get("to_x"), args.get("to_y"), bounds)
                if sidecar_caller is None and platform.system() == "Darwin":
                    try:
                        res = _post_macos_drag(fx, fy, tx, ty)
                        return {"ok": True, "via": "decisions_quartz", "result": res}
                    except Exception as exc:
                        logger.info("in-process drag unavailable, trying Sidecar: %s", exc)
                # Omit *_norm_* so the sidecar drags using exact pinned desktop points.
                res = call_sidecar(
                    "drag_to",
                    {"from_x": fx, "from_y": fy, "to_x": tx, "to_y": ty},
                    timeout=15,
                )
            else:
                res = call_sidecar(
                    "drag_to",
                    {
                        "from_norm_x": float(args.get("from_norm_x", 0.5)),
                        "from_norm_y": float(args.get("from_norm_y", 0.5)),
                        "to_norm_x": float(args.get("to_norm_x", 0.5)),
                        "to_norm_y": float(args.get("to_norm_y", 0.5)),
                    },
                    timeout=15,
                )
            return {"ok": bool(res.get("success", True)), "result": res}

        if tool_name == "type_text":
            if sidecar_caller is None:
                return run_type_text(args.get("text"), call_sidecar)
            res = call_sidecar("type_clipboard", {"text": str(args.get("text") or "")}, timeout=15)
            return {"ok": bool(res.get("success", True)), "result": res}

        if tool_name == "press_keys":
            return run_press_keys(args.get("keys"), call_sidecar)

        if tool_name == "scroll":
            import platform

            params: Dict[str, Any] = {
                "direction": str(args.get("direction") or "down"),
                "amount": int(args.get("amount") or 3),
            }
            if use_pinned:
                px, py = _validate_pinned_point(args.get("x"), args.get("y"), bounds)
                if sidecar_caller is None and platform.system() == "Darwin":
                    try:
                        res = _post_macos_scroll(px, py, params["direction"], params["amount"])
                        return {"ok": True, "via": "decisions_quartz", "result": res}
                    except Exception as exc:
                        logger.info("in-process scroll unavailable, trying Sidecar: %s", exc)
                params["x"] = px
                params["y"] = py
            elif "norm_x" in args:
                params["norm_x"] = float(args["norm_x"])
                params["norm_y"] = float(args.get("norm_y", 0.5))
            res = call_sidecar("scroll", params, timeout=10)
            return {"ok": bool(res.get("success", True)), "result": res}

        if tool_name == "launch_app":
            res = call_sidecar("launch_app", {"executable": str(args.get("executable") or "")}, timeout=15)
            return {"ok": bool(res.get("success", True)), "result": res}

        if tool_name == "focus_window":
            from distr.core.agent.tools.input.window_ops import resolve_live_focus_target

            windows = None
            try:
                listed = call_sidecar("list_windows", {}, timeout=10)
                windows = (listed or {}).get("windows") or []
            except Exception:
                windows = None
            target = resolve_live_focus_target(
                str(args.get("process_name") or args.get("app_name") or ""),
                str(args.get("title") or ""),
                windows=windows,
            )
            pid = int(target.get("pid") or 0)
            if pid <= 0:
                return {
                    "ok": False,
                    "error": str(target.get("error") or "no matching window"),
                    "open_apps": list(target.get("open_apps") or []),
                }
            import platform

            if sidecar_caller is None and platform.system() == "Darwin":
                try:
                    if _activate_macos_pid(pid):
                        return {
                            "ok": True,
                            "activated": True,
                            "via": "decisions_appkit",
                            "pid": pid,
                            "app": target.get("name"),
                            "matched_via": target.get("source"),
                        }
                except Exception as exc:
                    logger.info("in-process focus_window unavailable, trying Sidecar: %s", exc)
            res = call_sidecar("focus_window", {"pid": pid}, timeout=10)
            return {
                "ok": bool(res.get("success", True)),
                "activated": bool(res.get("success", True)),
                "pid": pid,
                "app": target.get("name"),
                "matched_via": target.get("source"),
            }

        return {"ok": False, "error": f"Unknown live desktop tool: {tool_name}"}
    except Exception as exc:
        logger.warning("GeminiLiveDesktop: tool %s failed: %s", tool_name, exc)
        return {"ok": False, "error": str(exc)}


class GeminiLiveDesktopSession:
    """Bidirectional Gemini Live WebSocket session with screen streaming and sidecar tool dispatch."""

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        fps: float = 1.0,
        response_modalities: Optional[List[str]] = None,
        on_text: Optional[Callable[[str], None]] = None,
        on_audio: Optional[Callable[[bytes], None]] = None,
        sidecar_caller: Optional[Callable[..., Dict[str, Any]]] = None,
    ) -> None:
        self.session_id = f"gemini-live-{uuid.uuid4().hex[:8]}"
        self.api_key = (api_key or "").strip() or self._resolve_api_key()
        self.model = (model or "").strip() or self._resolve_model()
        self.fps = max(0.25, min(2.0, float(fps or 1.0)))
        self.response_modalities = list(response_modalities or ["TEXT"])
        self.on_text = on_text
        self.on_audio = on_audio
        self._sidecar_caller = sidecar_caller
        self._frames = LiveFrames()
        from distr.core.agent.services.live.basejump_reflex import ZeroIdleFrameScheduler

        self._frame_scheduler = ZeroIdleFrameScheduler(
            active_min_interval_s=max(0.25, 1.0 / max(0.25, self.fps)),
            idle_heartbeat_s=15.0,
        )
        self._ws = None
        self._running = False
        self._tasks: List[asyncio.Task] = []

    @staticmethod
    def _resolve_api_key() -> str:
        env_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
        if env_key:
            return env_key
        try:
            from distr.core.settings import load_settings_from_db

            return str((load_settings_from_db() or {}).get("gemini_key") or "").strip()
        except Exception:
            return ""

    @staticmethod
    def _resolve_model() -> str:
        try:
            from distr.core.settings import load_settings_from_db

            configured = str((load_settings_from_db() or {}).get("gemini_live_model") or "").strip()
            if configured:
                return configured
        except Exception:
            pass
        return DEFAULT_GEMINI_LIVE_MODEL

    def build_setup_payload(self) -> Dict[str, Any]:
        model_ref = self.model if self.model.startswith("models/") else f"models/{self.model}"
        return {
            "setup": {
                "model": model_ref,
                "generationConfig": {"responseModalities": self.response_modalities},
                "systemInstruction": {
                    "parts": [{"text": LIVE_DESKTOP_SYSTEM_INSTRUCTION}],
                },
                "tools": [{"functionDeclarations": DESKTOP_LIVE_FUNCTION_DECLARATIONS}],
            }
        }

    async def start(self, ws_connect: Optional[Callable[..., Any]] = None) -> None:
        if not self.api_key:
            raise RuntimeError("Gemini API key is required for Gemini Live desktop mode (set gemini_key in Settings).")
        if ws_connect is None:
            import websockets
            ws_connect = websockets.connect

        url = f"{GEMINI_LIVE_WS_URL}?key={self.api_key}"
        self._ws = await ws_connect(url, max_size=16 * 1024 * 1024)
        await self._ws.send(json.dumps(self.build_setup_payload()))
        self._running = True

        from distr.core.agent.tools.input.computer_use_live import mark_computer_use_active

        mark_computer_use_active(self.session_id, True)
        self._tasks = [
            asyncio.create_task(self._receive_loop(), name=f"{self.session_id}-recv"),
            asyncio.create_task(self._screen_stream_loop(), name=f"{self.session_id}-screen"),
        ]
        logger.info("GeminiLiveDesktop[%s]: connected (model=%s, fps=%.2f)", self.session_id, self.model, self.fps)

    async def send_text(self, text: str) -> None:
        if not self._ws or not self._running or not str(text or "").strip():
            return
        await self._ws.send(json.dumps({
            "clientContent": {
                "turns": [{"role": "user", "parts": [{"text": str(text).strip()}]}],
                "turnComplete": True,
            }
        }))

    async def send_audio_chunk(self, pcm16_bytes: bytes, sample_rate: int = 16000) -> None:
        if not self._ws or not self._running or not pcm16_bytes:
            return
        await self._ws.send(json.dumps({
            "realtimeInput": {
                "mediaChunks": [{
                    "mimeType": f"audio/pcm;rate={int(sample_rate)}",
                    "data": base64.b64encode(pcm16_bytes).decode("ascii"),
                }]
            }
        }))

    async def send_screen_frame(self, jpeg_b64: str) -> None:
        if not self._ws or not self._running or not jpeg_b64:
            return
        await self._ws.send(json.dumps({
            "realtimeInput": {
                "mediaChunks": [{"mimeType": "image/jpeg", "data": jpeg_b64}]
            }
        }))

    async def _screen_stream_loop(self) -> None:
        interval = 1.0 / self.fps
        while self._running:
            try:
                jpeg_b64 = await asyncio.to_thread(self._capture_frame_b64)
                if jpeg_b64:
                    await self.send_screen_frame(jpeg_b64)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.debug("GeminiLiveDesktop[%s]: frame capture skipped", self.session_id, exc_info=True)
            await asyncio.sleep(interval)

    def _capture_frame_b64(self) -> str:
        call_sidecar = self._sidecar_caller
        if call_sidecar is None:
            from distr.core.agent.tools.input.sidecar_http import call_sidecar_tool
            call_sidecar = call_sidecar_tool
        res = call_sidecar("capture_screen", {"transport": "shm", "format": "jpeg", "max_width": 1280}, timeout=5)
        image = self._frames.prepare(res or {})
        if image is None:
            return ""
        should_send, _reason, _score = self._frame_scheduler.should_send(image)
        if not should_send:
            return ""
        return base64.b64encode(encode_jpeg(image)).decode("ascii")

    _PARALLEL_SAFE_LIVE_TOOLS = frozenset(
        {
            "draw_annotation",
            "clear_annotations",
            "highlight_region",
            "capture_screen",
            "inspect_ui",
            "get_active_window",
            "list_browser_tabs",
            "find_target",
        }
    )

    async def handle_server_message(self, message: Dict[str, Any]) -> None:
        """Process one decoded JSON message from Gemini Live (toolCall or serverContent)."""
        tool_call = message.get("toolCall")
        if isinstance(tool_call, dict):
            fn_calls = tool_call.get("functionCalls") or []
            responses: List[Dict[str, Any]] = []

            async def _run_one(call: Dict[str, Any]) -> Dict[str, Any]:
                cid = str(call.get("id") or "")
                fname = str(call.get("name") or "")
                fargs = call.get("args") if isinstance(call.get("args"), dict) else {}
                outcome = await asyncio.to_thread(
                    execute_live_desktop_tool,
                    fname,
                    fargs,
                    sidecar_caller=self._sidecar_caller,
                )
                return {"id": cid, "name": fname, "response": outcome}

            if len(fn_calls) > 1 and all(
                str(c.get("name") or "") in self._PARALLEL_SAFE_LIVE_TOOLS for c in fn_calls
            ):
                responses = list(await asyncio.gather(*(_run_one(c) for c in fn_calls)))
            else:
                for call in fn_calls:
                    responses.append(await _run_one(call))

            if responses and self._ws is not None:
                self._frame_scheduler.trigger_burst()
                await self._ws.send(json.dumps({"toolResponse": {"functionResponses": responses}}))

        server_content = message.get("serverContent")
        if isinstance(server_content, dict):
            model_turn = server_content.get("modelTurn") or {}
            for part in model_turn.get("parts") or []:
                if isinstance(part, dict):
                    if part.get("text") and self.on_text:
                        self.on_text(str(part["text"]))
                    inline = part.get("inlineData")
                    if isinstance(inline, dict) and inline.get("data") and self.on_audio:
                        try:
                            self.on_audio(base64.b64decode(inline["data"]))
                        except Exception:
                            pass

    async def _receive_loop(self) -> None:
        while self._running and self._ws is not None:
            try:
                raw = await self._ws.recv()
                if not raw:
                    continue
                msg = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
                if isinstance(msg, dict):
                    await self.handle_server_message(msg)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.info("GeminiLiveDesktop[%s]: receive loop ended (%s)", self.session_id, exc)
                self._running = False
                break

    async def stop(self) -> None:
        self._running = False
        for task in self._tasks:
            task.cancel()
        self._tasks.clear()
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
        from distr.core.agent.tools.input.computer_use_live import (
            get_annotation_bus,
            mark_computer_use_active,
        )

        mark_computer_use_active(self.session_id, False)
        get_annotation_bus().clear_annotations()
        logger.info("GeminiLiveDesktop[%s]: stopped", self.session_id)

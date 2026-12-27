"""Semantic Action Compiler.

Compiles raw recorded event streams (both legacy v1 and context-enriched v2)
into:
  1. Structured semantic steps (focus_app, click, double_click, drag, scroll,
     type, hotkey, wait, prompt_secret) with app/window/AX context and
     calibrated fallback coordinates.
  2. Basejump / DesktopRoutine command lines compatible with
     ``distr.core.safety.commands.parse_command_line`` and ``SafetyGate``.
  3. A compact, chronological ``basejump_brief`` (Context & Order Log) that
     Basejump Live can read, interpret, adapt to changed screens, and execute.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
from typing import Any

_MODIFIER_CANON = {
    "shift": "shift", "shift_l": "shift", "shift_r": "shift",
    "ctrl": "control", "ctrl_l": "control", "ctrl_r": "control", "control": "control",
    "alt": "option", "alt_l": "option", "alt_r": "option", "option": "option",
    "cmd": "cmd", "cmd_l": "cmd", "cmd_r": "cmd", "command": "cmd",
}

_SPECIAL_KEY_CANON = {
    "enter": "enter", "return": "enter", "tab": "tab", "esc": "escape", "escape": "escape",
    "backspace": "backspace", "delete": "delete", "up": "up", "down": "down",
    "left": "left", "right": "right", "home": "home", "end": "end",
    "page_up": "page_up", "page_down": "page_down", "space": "space",
    "f1": "f1", "f2": "f2", "f3": "f3", "f4": "f4", "f5": "f5", "f6": "f6",
    "f7": "f7", "f8": "f8", "f9": "f9", "f10": "f10", "f11": "f11", "f12": "f12",
}

_DESTRUCTIVE_KEYWORDS = (
    "delete", "remove", "trash", "erase", "send", "submit", "pay", "purchase",
    "buy", "checkout", "confirm order", "publish", "deploy", "quit", "terminate",
)

_MIN_MEANINGFUL_WAIT_S = 0.6
_MAX_COMPILED_WAIT_S = 10.0
_DOUBLE_CLICK_WINDOW_S = 0.35
_DOUBLE_CLICK_MAX_DIST_PX = 8.0


def _quote(text: str) -> str:
    escaped = str(text or "").replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r")
    return f'"{escaped}"'


@dataclass
class SemanticStep:
    index: int
    kind: str  # focus_app | click | double_click | drag | scroll | type | hotkey | wait | prompt_secret
    summary: str
    params: dict[str, Any] = field(default_factory=dict)
    context: dict[str, Any] = field(default_factory=dict)
    basejump_command: str | None = None
    risk_flag: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CompiledAction:
    schema_version: int = 2
    action_id: int | None = None
    title: str = ""
    inferred_title: str = ""
    raw_event_count: int = 0
    step_count: int = 0
    apps_used: list[str] = field(default_factory=list)
    steps: list[SemanticStep] = field(default_factory=list)
    basejump_commands: list[str] = field(default_factory=list)
    basejump_brief: str = ""
    risk_summary: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "action_id": self.action_id,
            "title": self.title,
            "inferred_title": self.inferred_title,
            "raw_event_count": self.raw_event_count,
            "step_count": self.step_count,
            "apps_used": list(self.apps_used),
            "steps": [s.to_dict() for s in self.steps],
            "basejump_commands": list(self.basejump_commands),
            "basejump_brief": self.basejump_brief,
            "risk_summary": dict(self.risk_summary),
        }


def _describe_target(ctx: dict[str, Any], x: int, y: int) -> str:
    parts: list[str] = []
    role = ctx.get("ax_role") or ""
    label = ctx.get("ax_title") or ctx.get("ax_label") or ctx.get("ax_identifier") or ""
    if role and label:
        parts.append(f"{role} '{label}'")
    elif label:
        parts.append(f"'{label}'")
    elif role:
        parts.append(role)
    if ctx.get("app"):
        parts.append(f"in {ctx['app']}")
    if ctx.get("rel_x") is not None and ctx.get("rel_y") is not None:
        parts.append(f"(rel {ctx['rel_x']:.2f}, {ctx['rel_y']:.2f} | abs {x},{y})")
    else:
        parts.append(f"at ({x}, {y})")
    return " ".join(parts)


def _check_click_risk(ctx: dict[str, Any]) -> str | None:
    text = " ".join(
        str(ctx.get(k) or "") for k in ("ax_title", "ax_label", "ax_identifier", "window_title")
    ).lower()
    for kw in _DESTRUCTIVE_KEYWORDS:
        if kw in text:
            return f"possible_destructive_target:{kw}"
    return None


def compile_recording(
    raw_events: dict[str, Any],
    *,
    title: str = "",
    action_id: int | None = None,
) -> CompiledAction:
    """Compile raw JSON recording dict into a semantic, Basejump-interpretable trace."""
    if not isinstance(raw_events, dict):
        raw_events = {}

    def _sort_key(item):
        try:
            return int(item[0])
        except (ValueError, TypeError):
            return 0

    ordered = [ev for _, ev in sorted(raw_events.items(), key=_sort_key) if isinstance(ev, dict)]

    steps: list[SemanticStep] = []
    apps_used: list[str] = []
    current_app: str = ""
    typed_buf: list[str] = []
    typed_ctx: dict[str, Any] = {}
    held_mods: set[str] = set()
    accumulated_wait_s: float = 0.0
    last_click_info: tuple[int, int, str, float] | None = None
    elapsed_cursor_s: float = 0.0
    drag_start: tuple[int, int, str, dict[str, Any]] | None = None
    drag_last: tuple[int, int] | None = None
    has_secret_redactions = False
    destructive_hints: list[str] = []

    def _add_step(
        kind: str,
        summary: str,
        params: dict[str, Any],
        context: dict[str, Any] | None = None,
        basejump_command: str | None = None,
        risk_flag: str | None = None,
    ):
        step = SemanticStep(
            index=len(steps) + 1,
            kind=kind,
            summary=summary,
            params=params,
            context=dict(context or {}),
            basejump_command=basejump_command,
            risk_flag=risk_flag,
        )
        steps.append(step)
        if risk_flag:
            destructive_hints.append(f"step {step.index}: {risk_flag}")

    def _flush_typed():
        nonlocal typed_buf, typed_ctx
        if not typed_buf:
            return
        text = "".join(typed_buf)
        typed_buf = []
        ctx = dict(typed_ctx)
        typed_ctx = {}
        _add_step(
            "type",
            f"Type {text!r}",
            {"text": text},
            context=ctx,
            basejump_command=f"type {_quote(text)}",
        )

    def _flush_wait():
        nonlocal accumulated_wait_s
        if accumulated_wait_s >= _MIN_MEANINGFUL_WAIT_S and steps:
            capped = round(min(accumulated_wait_s, _MAX_COMPILED_WAIT_S), 2)
            _add_step(
                "wait",
                f"Wait {capped:.2f}s",
                {"seconds": capped},
                basejump_command=f"wait {capped:.2f}",
            )
        accumulated_wait_s = 0.0

    def _note_app(ctx: dict[str, Any]):
        nonlocal current_app
        app = str(ctx.get("app") or "").strip()
        if not app:
            return
        if app not in apps_used:
            apps_used.append(app)
        if app != current_app:
            _flush_typed()
            current_app = app
            _add_step(
                "focus_app",
                f"Focus application {app}",
                {"app": app, "bundle_id": ctx.get("bundle_id") or ""},
                context={"app": app, "bundle_id": ctx.get("bundle_id") or "", "window_title": ctx.get("window_title") or ""},
                basejump_command=f"open {_quote(app)}",
            )

    for ev in ordered:
        etype = str(ev.get("type") or "").strip().lower()
        details = str(ev.get("details") or "").strip()
        ctx = ev.get("context") if isinstance(ev.get("context"), dict) else {}
        try:
            dt = max(0.0, float(ev.get("time_since_last_event") or 0.0))
        except (ValueError, TypeError):
            dt = 0.0
        elapsed_cursor_s += dt
        accumulated_wait_s += dt

        if etype == "security" and "redacted_secret_input" in details:
            _flush_typed()
            _note_app(ctx)
            accumulated_wait_s = 0.0
            has_secret_redactions = True
            _add_step(
                "prompt_secret",
                "User entered secret/password in secure field (redacted)",
                {"reason": "AXSecureTextField"},
                context=ctx,
                basejump_command=None,
                risk_flag="secure_field_input",
            )
            continue

        if etype == "mouse":
            parts = [p.strip() for p in details.split(", ")]
            if len(parts) < 2:
                continue
            m_action = parts[0].lower()
            coords = parts[1].split(",")
            if len(coords) < 2:
                continue
            try:
                x, y = int(float(coords[0])), int(float(coords[1]))
            except (ValueError, TypeError):
                continue

            if m_action in ("move", "initial_position"):
                if m_action == "initial_position":
                    _note_app(ctx)
                    accumulated_wait_s = 0.0
                continue

            if m_action == "click":
                _flush_typed()
                _note_app(ctx)
                _flush_wait()
                btn = parts[2].lower() if len(parts) >= 3 else "left"
                drag_start = (x, y, btn, dict(ctx))
                drag_last = None

                # Detect double-click
                if (
                    last_click_info is not None
                    and last_click_info[2] == btn
                    and (elapsed_cursor_s - last_click_info[3]) <= _DOUBLE_CLICK_WINDOW_S
                    and abs(x - last_click_info[0]) <= _DOUBLE_CLICK_MAX_DIST_PX
                    and abs(y - last_click_info[1]) <= _DOUBLE_CLICK_MAX_DIST_PX
                    and steps
                    and steps[-1].kind == "click"
                ):
                    prev = steps.pop()
                    target_desc = _describe_target(ctx or prev.context, x, y)
                    risk_flag = _check_click_risk(ctx or prev.context)
                    _add_step(
                        "double_click",
                        f"Double-click {target_desc}",
                        {"x": x, "y": y, "button": btn},
                        context=ctx or prev.context,
                        basejump_command=f"double {x} {y}",
                        risk_flag=risk_flag,
                    )
                    last_click_info = None
                else:
                    target_desc = _describe_target(ctx, x, y)
                    risk_flag = _check_click_risk(ctx)
                    _add_step(
                        "click",
                        f"Click {target_desc}",
                        {"x": x, "y": y, "button": btn},
                        context=ctx,
                        basejump_command=f"click {x} {y}",
                        risk_flag=risk_flag,
                    )
                    last_click_info = (x, y, btn, elapsed_cursor_s)
                continue

            if m_action == "drag":
                drag_last = (x, y)
                continue

            if m_action == "release":
                if drag_start is not None and drag_last is not None:
                    sx, sy, btn, sctx = drag_start
                    ex, ey = drag_last
                    if abs(ex - sx) > 8 or abs(ey - sy) > 8:
                        if steps and steps[-1].kind == "click":
                            steps.pop()
                        _add_step(
                            "drag",
                            f"Drag ({sx},{sy}) -> ({ex},{ey}) ({btn})",
                            {"from_x": sx, "from_y": sy, "to_x": ex, "to_y": ey, "button": btn},
                            context=sctx,
                            basejump_command=f"drag {sx} {sy} {ex} {ey}",
                        )
                drag_start = None
                drag_last = None
                continue

            if m_action == "scroll":
                _flush_typed()
                _note_app(ctx)
                _flush_wait()
                dx, dy = 0, 0
                if len(parts) >= 3:
                    deltas = parts[2].split(",")
                    if len(deltas) >= 2:
                        try:
                            dx, dy = int(float(deltas[0])), int(float(deltas[1]))
                        except (ValueError, TypeError):
                            pass
                _add_step(
                    "scroll",
                    f"Scroll ({dx}, {dy}) at ({x}, {y})",
                    {"x": x, "y": y, "dx": dx, "dy": dy},
                    context=ctx,
                    basejump_command=f"scroll {dx} {dy}",
                )
                continue

        elif etype == "keyboard":
            if details.startswith("Press "):
                raw_key = details[6:].strip()
                low = raw_key.lower()
                if low in _MODIFIER_CANON:
                    held_mods.add(_MODIFIER_CANON[low])
                    continue

                _note_app(ctx)
                non_shift_mods = held_mods - {"shift"}

                if non_shift_mods or low in _SPECIAL_KEY_CANON:
                    if low == "space" and not non_shift_mods:
                        if not typed_buf:
                            _flush_wait()
                            typed_ctx = dict(ctx)
                        typed_buf.append(" ")
                        accumulated_wait_s = 0.0
                        continue
                    if low == "backspace" and not non_shift_mods and typed_buf:
                        typed_buf.pop()
                        accumulated_wait_s = 0.0
                        continue

                    _flush_typed()
                    _flush_wait()
                    key_name = _SPECIAL_KEY_CANON.get(low, low)
                    ordered_mods = [m for m in ("cmd", "control", "option", "shift") if m in held_mods]
                    combo = "+".join(ordered_mods + [key_name])
                    risk_flag = None
                    if set(ordered_mods) == {"cmd"} and key_name in ("q", "w", "enter", "backspace"):
                        risk_flag = f"sensitive_chord:{combo}"
                    _add_step(
                        "hotkey",
                        f"Press {combo}",
                        {"keys": ordered_mods + [key_name], "combo": combo},
                        context=ctx,
                        basejump_command=f"press {combo}",
                        risk_flag=risk_flag,
                    )
                    continue

                # Regular printable character
                if len(raw_key) == 1:
                    if not typed_buf:
                        _flush_wait()
                        typed_ctx = dict(ctx)
                    ch = raw_key.upper() if ("shift" in held_mods and raw_key.isalpha()) else raw_key
                    typed_buf.append(ch)
                    accumulated_wait_s = 0.0
            elif details.startswith("Release "):
                raw_key = details[8:].strip().lower()
                if raw_key in _MODIFIER_CANON:
                    held_mods.discard(_MODIFIER_CANON[raw_key])

    _flush_typed()

    basejump_commands = [s.basejump_command for s in steps if s.basejump_command]
    inferred_title = title.strip() if title and title.strip() else (
        f"Workflow in {', '.join(apps_used[:2])}" if apps_used else "Recorded Action"
    )

    brief_lines = [
        f"Recorded Action: {inferred_title}" + (f" (id={action_id})" if action_id is not None else ""),
        f"Apps Observed: {', '.join(apps_used) if apps_used else 'Unknown (coordinate-only recording)'}",
        f"Compiled Steps ({len(steps)} from {len(ordered)} raw events):",
    ]
    for step in steps:
        flag = f" [RISK: {step.risk_flag}]" if step.risk_flag else ""
        brief_lines.append(f"  {step.index}. {step.summary}{flag}")
    if has_secret_redactions:
        brief_lines.append("Note: Secret/password input was redacted during capture; prompt the user before continuing.")

    return CompiledAction(
        schema_version=2,
        action_id=action_id,
        title=title.strip() if title else inferred_title,
        inferred_title=inferred_title,
        raw_event_count=len(ordered),
        step_count=len(steps),
        apps_used=apps_used,
        steps=steps,
        basejump_commands=basejump_commands,
        basejump_brief="\n".join(brief_lines),
        risk_summary={
            "has_secret_redactions": has_secret_redactions,
            "destructive_hints": destructive_hints,
            "requires_review": bool(has_secret_redactions or destructive_hints),
        },
    )


def compile_recording_file(
    file_path: str | Path,
    *,
    title: str = "",
    action_id: int | None = None,
) -> CompiledAction:
    """Load a recording JSON file and compile it into a CompiledAction."""
    with open(file_path, "r", encoding="utf-8") as f:
        raw = json.load(f)
    return compile_recording(raw, title=title, action_id=action_id)

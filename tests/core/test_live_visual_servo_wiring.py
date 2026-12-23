"""Actuator wiring tests for Lock-On Pillar C: visual-servo fallback on no-AX targets.

When the pre-click hit-test returns "unverified" (no accessibility element under the
resolved point — canvas/games/custom-drawn UIs), the actuator re-captures a fresh frame,
localises the target patch against the frame the resolver saw and corrects the click
point locally before dispatch. When the hit-test is "matched", the servo never runs.
"""

from __future__ import annotations

import json
from typing import Any

import numpy as np
from PIL import Image
import pytest

from distr.core.agent.services.live.actuator import BaseJumpActuator
from distr.core.agent.services.live.screen_index import HitElement
from distr.core.agent.services.live.target_resolver import AXElement
from distr.gui.oracle.live_panel import LiveDisplayOption

_DISPLAY = (LiveDisplayOption("1", "Built-in Retina", 1512, 982, 0, 0, is_primary=True),)
_TARGET_DESKTOP = (300, 200)


def _servo_frames():
    """Reference frame with a textured patch at the target, and a current frame with the patch shifted (+8, -6) px."""
    rng = np.random.RandomState(7)
    w, h = 640, 360
    sx = w / 1512.0
    sy = h / 982.0
    cx, cy = int(round(_TARGET_DESKTOP[0] * sx)), int(round(_TARGET_DESKTOP[1] * sy))
    half_w, half_h = 20, 12
    tex = rng.randint(60, 240, size=(2 * half_h, 2 * half_w, 3)).astype(np.uint8)
    ref = np.full((h, w, 3), 40, dtype=np.uint8)
    cur = np.full((h, w, 3), 40, dtype=np.uint8)
    ref[cy - half_h : cy + half_h, cx - half_w : cx + half_w] = tex
    cur[cy - half_h - 6 : cy + half_h - 6, cx - half_w + 8 : cx + half_w + 8] = tex
    return Image.fromarray(ref), Image.fromarray(cur)


class _FakeBackgroundInput:
    def __init__(self, *, on_click=None, target_win=(500, 11)):
        self.clicks: list[tuple[int, int, str]] = []
        self._on_click = on_click
        self.target_win = target_win
        self.bound_window = None

    def available(self) -> bool:
        return True

    def window_at(self, x: int, y: int):
        return (self.target_win[0], self.target_win[1], 0, 0)

    def click(self, x: int, y: int, action: str = "click") -> dict[str, Any]:
        self.clicks.append((int(x), int(y), str(action)))
        if self._on_click is not None:
            self._on_click(int(x), int(y), str(action))
        return {"ok": True, "via": "pid-events", "moved_real_pointer": False}

    def scroll(self, x, y, direction="down", amount=3):
        return {"ok": True, "via": "pid-events", "moved_real_pointer": False}

    def keyboard(self, tool_name, args):
        return {"ok": True, "via": "ax-text", "text_verified": True}

    def type_text(self, *a, **kw):
        return {"ok": True, "via": "ax-text", "text_verified": True}

    def press_keys(self, *a, **kw):
        return {"ok": True, "via": "pid-events"}


def _make_actuator(tmp_path, monkeypatch, *, hit_test_fn, capture_fn, bg=None):
    monkeypatch.setattr(
        "distr.core.agent.services.live.live_control.WindowControl.windows",
        lambda self: iter([((500, 11), "Blender")]),
    )
    monkeypatch.setattr(
        "distr.core.agent.services.live.live_control.WindowControl.signature",
        lambda self: None,
    )
    ax_items = [
        AXElement(
            role="AXButton",
            label="Canvas Button",
            x=_TARGET_DESKTOP[0],
            y=_TARGET_DESKTOP[1],
            width=80,
            height=30,
            display_id="1",
            owner="Blender",
            is_frontmost=True,
            tree_path="Blender > AXButton['Canvas Button']",
        )
    ]
    return BaseJumpActuator(
        displays=_DISPLAY,
        background_input=bg or _FakeBackgroundInput(),
        frame_capturer=capture_fn,
        ax_collector=lambda _d: ax_items,
        foreground_inspector=lambda: {
            "frontmost_owner": "Blender",
            "window_title": "scene",
            "pid": 500,
            "modal_surface": "",
        },
        scroll_inspector=lambda _pid: {"scrollable": False, "can_scroll_down": False, "can_scroll_up": False},
        pointer_pos_fn=lambda: (900, 600),
        diagnostic_root_dir=tmp_path,
        hit_test_fn=hit_test_fn,
    )


def _click(actuator, run_id: str):
    return actuator.act_sync(
        run_id=run_id,
        goal={"verb": "click", "target": "Canvas Button", "success_condition": "clicked", "prohibited_actions": []},
        step={"verb": "click", "target_query": "Canvas Button"},
        verify_condition="clicked",
        request_frame=False,
    )


def test_actuator_servo_corrects_click_point_when_hit_test_unverified(tmp_path, monkeypatch):
    ref, cur = _servo_frames()
    captures = {"n": 0}

    def capture():
        captures["n"] += 1
        return ref if captures["n"] == 1 else cur

    bg = _FakeBackgroundInput()
    actuator = _make_actuator(tmp_path, monkeypatch, hit_test_fn=lambda _x, _y: None, capture_fn=capture, bg=bg)

    res = _click(actuator, "run-servo")

    # Hit-test could not verify (no AX at the point) → servo ran.
    assert res["lock"]["status"] == "unverified"
    servo = res["servo"]
    assert servo["reason"] in ("shifted", "ok")
    assert servo["confidence"] > 0.9
    assert (servo["original_x"], servo["original_y"]) == _TARGET_DESKTOP
    # Patch moved (+8, -6) capture px; at 640/1512 x, 360/982 y that is ≈ (+19, -16) desktop points.
    assert abs(servo["x"] - 319) <= 2 and abs(servo["y"] - 184) <= 2
    assert res["servo"]["shift_x"] != 0 and res["servo"]["shift_y"] != 0

    # The click was dispatched at the servo-corrected desktop point, not the stale one.
    assert len(bg.clicks) == 1
    cx, cy, action = bg.clicks[0]
    assert action == "click"
    assert (cx, cy) == (servo["x"], servo["y"])
    assert (cx, cy) != _TARGET_DESKTOP
    # located_target reflects the corrected point.
    assert res["located_target"]["bounds"]["center_x"] == cx
    assert res["located_target"]["bounds"]["center_y"] == cy
    # At least: pre capture + servo capture (+ post captures).
    assert captures["n"] >= 2

    # The audit export carries the servo record too.
    export_path = actuator.export_run("run-servo", tmp_path / "run-servo.json")
    exported = json.loads(export_path.read_text(encoding="utf-8"))
    assert '"servo"' in json.dumps(exported)


def test_actuator_skips_servo_when_lock_matches(tmp_path, monkeypatch):
    ref, cur = _servo_frames()

    def capture():
        return cur

    bg = _FakeBackgroundInput()
    hit = HitElement(role="AXButton", label="Canvas Button", x=_TARGET_DESKTOP[0], y=_TARGET_DESKTOP[1], width=80, height=30)
    actuator = _make_actuator(tmp_path, monkeypatch, hit_test_fn=lambda _x, _y: hit, capture_fn=capture, bg=bg)

    res = _click(actuator, "run-servo-matched")
    assert res["lock"]["status"] == "matched"
    assert "servo" not in res
    assert bg.clicks == [(_TARGET_DESKTOP[0], _TARGET_DESKTOP[1], "click")]

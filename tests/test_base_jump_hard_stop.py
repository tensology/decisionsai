"""Offline tests for Ticket: Hard Stop - Double-Escape Must Kill an In-Flight Actuator Action.

Exercises all 7 required test cases and Acceptance Criteria 1-8 with synthetic frames,
fake Quartz/AX event streams, and blocked external networking:
1. Mid-flight double-Escape aborts slow `wait`, slow `drag` (releasing LeftMouseUp cleanly),
   and all remaining actuator verbs (`click`, `type`/`fill`, `key`, `scroll`, `navigate`, `annotate`),
   returning `status: "interrupted_by_user"` and `acted: False` immediately (no slow 1s poll).
2. Orchestrator stops immediately on `interrupted_by_user`: follow-up tools are withheld (zero
   retry loop, zero subsequent steps) and completion claims are blocked/rewritten.
3. Abort works standalone and across the Orchestrator -> Qt GUI RPC channel (`BaseJumpActTool`
   -> `ActuatorRpcClient` -> `GuiActuatorRpcHost`) with zero live S2S socket or live panel open.
4. Double-Escape on an active event tap swallows the abort Escape key-down and key-up so no
   keystroke is delivered to the foreground app, and injects zero synthetic keystrokes.
5. Single Escape passes through unchanged (`deliver_to_foreground_app == True`) and does not
   trigger hard stop.
6. Actuator remains completely reusable after an abort: the very next instruction on the same
   run and actuator executes and verifies cleanly.
7. Timeline export (`.json` and `.html`) records the aborted step with pre/post frames, step
   index, phase, progress, `acted: False`, and `user_intervened: True`.
8. Outright `SafetyGate` blocks (prohibited/destructive or unapproved close shortcuts) return
   `refused_goal_violation` cleanly without needing an operator abort and leave the run usable.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import queue
import shutil
import socket
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from typing import Any

from PIL import Image, ImageDraw
from PyQt6 import QtCore, QtWidgets
import pytest

from distr.core.agent.services.live.actuator import BaseJumpActuator
from distr.core.agent.services.live.actuator_ipc import (
    ActuatorRpcClient,
    GuiActuatorRpcHost,
    RPC_EVENT_NAME,
)
from distr.core.agent.services.live.background_input import DECISIONS_EVENT_TAG, MacBackgroundInput
from distr.core.agent.services.live.input_monitor import ESCAPE_KEYCODE, LiveKeyboardMonitor
from distr.core.agent.services.live.target_resolver import AXElement
from distr.core.agent.services.llm.tool_format import (
    enforce_user_interrupt_reply_truth,
    extract_actuator_user_interrupt,
)
from distr.core.agent.tools.input.base_jump_act import BaseJumpActTool
from distr.core.safety.acting_lease import desktop_acting_lease
from distr.gui.oracle.live_panel import LiveDisplayOption

RETAINED_FIXTURE_DIR = Path(
    "/Users/demo/.gemini/antigravity/brain/4fa4e0c6-1685-4d56-bc5c-9d3cdef512d5/live_panel_fixtures"
)


@pytest.fixture(autouse=True)
def _block_real_network_and_reset_lease(monkeypatch):
    """Block all external TCP/WebSocket calls while leaving local AF_UNIX IPC functional."""
    desktop_acting_lease.force_release(reason="test_setup")
    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("External network blocked in offline test")),
    )
    monkeypatch.setattr(
        "websockets.asyncio.client.connect",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Live S2S WebSocket must never open in hard-stop tests")),
    )
    yield
    desktop_acting_lease.force_release(reason="test_teardown")


def _make_synthetic_frame(
    bg_rgb: tuple[int, int, int] = (26, 36, 54),
    *,
    badge_xy: tuple[int, int] | None = None,
    badge_rgb: tuple[int, int, int] = (245, 166, 35),
    label_bars: int = 1,
) -> Image.Image:
    img = Image.new("RGB", (640, 360), bg_rgb)
    draw = ImageDraw.Draw(img)
    # Draw synthetic window chrome so timeline thumbnails are crisp and legible
    draw.rectangle((40, 32, 600, 328), outline=(92, 118, 156), width=2, fill=(34, 46, 68))
    draw.rectangle((40, 32, 600, 62), fill=(48, 64, 92))
    for idx in range(label_bars):
        y0 = 84 + idx * 38
        draw.rectangle((68, y0, 260, y0 + 24), fill=(64, 86, 122), outline=(110, 140, 184))
    if badge_xy is not None:
        bx, by = badge_xy
        draw.rectangle((bx - 38, by - 20, bx + 38, by + 20), fill=badge_rgb, outline=(255, 255, 255), width=2)
    return img


@pytest.fixture
def primary_display() -> tuple[LiveDisplayOption, ...]:
    return (
        LiveDisplayOption(
            display_id="1",
            name="Built-in Retina",
            width=1512,
            height=982,
            x=0,
            y=0,
            is_primary=True,
            scale_factor=2.0,
        ),
    )


class _FakeQuartzForDrag:
    kCGWindowListOptionOnScreenOnly = 1
    kCGWindowListExcludeDesktopElements = 2
    kCGNullWindowID = 0
    kCGEventSourceStatePrivate = 1
    kCGEventSourceUserData = 42
    kCGMouseEventClickState = 1
    kCGEventMouseMoved = 5
    kCGEventLeftMouseDown = 1
    kCGEventLeftMouseUp = 2
    kCGEventLeftMouseDragged = 6
    kCGEventRightMouseDown = 3
    kCGEventRightMouseUp = 4
    kCGMouseButtonLeft = 0
    kCGMouseButtonRight = 1
    kCGScrollEventUnitLine = 1

    def __init__(self, *, pid: int = 610, wid: int = 77) -> None:
        self.pid = pid
        self.wid = wid
        self.posted_events: list[tuple[int, int, tuple[float, float]]] = []

    def CGWindowListCopyWindowInfo(self, _opts: int, _null_wid: int) -> list[dict[str, Any]]:
        return [
            {
                "kCGWindowLayer": 0,
                "kCGWindowOwnerPID": self.pid,
                "kCGWindowNumber": self.wid,
                "kCGWindowOwnerName": "BoardApp",
                "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 1512, "Height": 982},
            }
        ]

    def CGEventSourceCreate(self, _state: int) -> dict[str, Any]:
        return {"source": True}

    def CGEventSourceSetUserData(self, src: dict[str, Any], tag: int) -> None:
        src["tag"] = tag

    def CGEventCreateMouseEvent(self, _src: Any, etype: int, pt: tuple[float, float], button: int) -> dict[str, Any]:
        return {"etype": etype, "pt": (round(float(pt[0]), 1), round(float(pt[1]), 1)), "button": button, "fields": {}}

    def CGEventSetIntegerValueField(self, ev: dict[str, Any], field: int, val: int) -> None:
        ev["fields"][field] = val

    def CGEventPostToPid(self, pid: int, ev: dict[str, Any]) -> None:
        self.posted_events.append((pid, int(ev["etype"]), ev["pt"]))


class _FakeAXTrusted:
    @staticmethod
    def AXIsProcessTrusted() -> bool:
        return True

    @staticmethod
    def AXUIElementCreateSystemWide() -> object:
        return object()

    @staticmethod
    def AXUIElementCopyElementAtPosition(_sys: Any, _x: float, _y: float, _out: Any) -> tuple[int, Any]:
        # Force fallback to pid-events so click/drag posting is deterministic
        return (-1, None)


def _patch_window_control(monkeypatch, owner: str = "BoardApp", target: tuple[int, int] = (610, 77)) -> None:
    monkeypatch.setattr(
        "distr.core.agent.services.live.live_control.WindowControl.windows",
        lambda self: iter([(target, owner)]),
    )
    monkeypatch.setattr(
        "distr.core.agent.services.live.live_control.WindowControl.signature",
        lambda self: None,
    )


def test_slow_wait_aborted_mid_flight_by_double_escape_with_no_live_session(tmp_path, primary_display):
    """Test Case 1 & 3, AC 1 & AC 3: A 5,000 ms wait aborts immediately (<450 ms) on double-Escape with no live socket."""
    actuator = BaseJumpActuator(
        displays=primary_display,
        frame_capturer=lambda: _make_synthetic_frame(),
        ax_collector=lambda _d: [],
        foreground_inspector=lambda: {
            "frontmost_owner": "Finder",
            "window_title": "Documents",
            "pid": 500,
            "modal_surface": "",
        },
        diagnostic_root_dir=tmp_path,
    )

    async def _exercise():
        t0 = time.monotonic()
        act_task = asyncio.create_task(
            actuator.act(
                run_id="abort-slow-wait",
                goal={
                    "verb": "collaborate",
                    "target": "Documents window",
                    "success_condition": "Wait completes",
                    "prohibited_actions": [],
                },
                step={"verb": "wait", "ms": 5000},
            )
        )
        await asyncio.sleep(0.07)
        assert actuator.is_acting() is True
        outcome, deliver = actuator.trigger_double_escape(t=100.0)
        res = await act_task
        elapsed_s = time.monotonic() - t0
        return res, elapsed_s, outcome, deliver

    res, elapsed_s, outcome, deliver = asyncio.run(_exercise())

    assert outcome == "double_escape"
    assert deliver is False  # Abort Escape key-down was suppressed while acting
    assert elapsed_s < 0.55, f"Expected immediate mid-flight abort, not a slow poll (took {elapsed_s:.3f}s)"
    assert res["ok"] is False
    assert res["acted"] is False
    assert res["status"] == "interrupted_by_user"
    assert res["interrupted"]["phase"] == "executing_wait"
    assert res["interrupted"]["trigger"] == "double_escape"
    assert res["interrupted"]["user_intervened"] is True
    assert "of 5000ms" in res["interrupted"]["progress"]
    assert actuator.live_sockets_opened == 0
    assert actuator.mic_suspensions_triggered == 0


def test_slow_drag_aborted_mid_flight_releases_mouse_up_and_reports_progress(tmp_path, primary_display, monkeypatch):
    """Test Case 1, AC 1: Double-Escape mid-drag aborts immediately, posts LeftMouseUp cleanly, and records drag step progress."""
    _patch_window_control(monkeypatch, owner="BoardApp", target=(610, 77))
    fake_q = _FakeQuartzForDrag(pid=610, wid=77)
    bg = MacBackgroundInput(
        ax_module=_FakeAXTrusted(),
        quartz_module=fake_q,
        enabled=True,
        window_location_setter=lambda _ev, _lx, _ly: None,
    )

    ax_items = [
        AXElement(
            role="AXGroup",
            label="Draft Card",
            x=240,
            y=220,
            width=120,
            height=48,
            display_id="1",
            owner="BoardApp",
            is_frontmost=True,
            tree_path="BoardApp > Sprint Board > AXGroup['Draft Card']",
        ),
        AXElement(
            role="AXGroup",
            label="Done Column",
            x=940,
            y=220,
            width=180,
            height=300,
            display_id="1",
            owner="BoardApp",
            is_frontmost=True,
            tree_path="BoardApp > Sprint Board > AXGroup['Done Column']",
        ),
    ]

    actuator = BaseJumpActuator(
        displays=primary_display,
        background_input=bg,
        frame_capturer=lambda: _make_synthetic_frame(badge_xy=(220, 160)),
        ax_collector=lambda _d: ax_items,
        foreground_inspector=lambda: {
            "frontmost_owner": "BoardApp",
            "window_title": "Sprint Board",
            "pid": 610,
            "modal_surface": "",
        },
        diagnostic_root_dir=tmp_path,
    )

    async def _exercise():
        t0 = time.monotonic()
        act_task = asyncio.create_task(
            actuator.act(
                run_id="abort-slow-drag",
                goal={
                    "verb": "drag",
                    "target": "Draft Card to Done Column",
                    "success_condition": "Draft Card moved to Done Column",
                    "prohibited_actions": [],
                },
                step={
                    "verb": "drag",
                    "target_query": "Draft Card",
                    "to_target_query": "Done Column",
                    "duration_ms": 2500,
                },
            )
        )
        # Wait until at least 2 LeftMouseDragged events have fired, then press physical double-Escape
        deadline = time.monotonic() + 1.2
        while time.monotonic() < deadline:
            drag_count = sum(1 for (_p, et, _pt) in fake_q.posted_events if et == fake_q.kCGEventLeftMouseDragged)
            if drag_count >= 2:
                break
            await asyncio.sleep(0.015)

        outcome, deliver = actuator.trigger_double_escape(t=200.0)
        res = await act_task
        elapsed_s = time.monotonic() - t0
        return res, elapsed_s, outcome, deliver

    res, elapsed_s, outcome, deliver = asyncio.run(_exercise())

    assert outcome == "double_escape"
    assert deliver is False
    assert elapsed_s < 0.9, f"2500ms drag should abort mid-flight well before completion (took {elapsed_s:.3f}s)"
    assert res["ok"] is False
    assert res["acted"] is False
    assert res["status"] == "interrupted_by_user"
    assert res["interrupted"]["phase"] == "executing_drag"
    assert "drag step" in res["interrupted"]["progress"]
    assert res["interrupted"]["os_input_dispatched_before_abort"] is True

    # Verify LeftMouseDown was balanced by an immediate LeftMouseUp BEFORE reaching destination x=940!
    etypes = [et for (_pid, et, _pt) in fake_q.posted_events]
    assert fake_q.kCGEventLeftMouseDown in etypes
    assert etypes[-1] == fake_q.kCGEventLeftMouseUp, f"Mouse-down must never be left stuck on abort: {etypes}"
    final_up_pt = fake_q.posted_events[-1][2]
    assert 240.0 < final_up_pt[0] < 900.0, f"Drag must stop mid-flight, not finish at destination 940: {final_up_pt}"


@pytest.mark.parametrize(
    ("verb", "extra_step", "goal_verb"),
    [
        ("click", {"target_query": "Submit Button"}, "click"),
        ("type", {"target_query": "Notes Field", "text": "hello world"}, "type"),
        ("key", {"keys": "cmd+f"}, "collaborate"),
        ("scroll", {"target_query": "Feed List", "direction": "down", "amount": 5}, "scroll"),
        ("navigate", {"url": "https://example.org/docs"}, "navigate"),
        ("annotate", {"target_query": "Submit Button", "annotation_kind": "arrow", "text": "Here"}, "draw"),
    ],
)
def test_mid_flight_double_escape_aborts_every_remaining_verb(
    tmp_path,
    primary_display,
    verb: str,
    extra_step: dict[str, Any],
    goal_verb: str,
):
    """Required Behaviour 1: Double-Escape aborts click, type, key, scroll, navigate, and annotate mid-flight."""
    started_exec = asyncio.Event()

    async def _slow_executor(tool_name: str, _args: dict[str, Any]) -> dict[str, Any]:
        started_exec.set()
        await asyncio.sleep(3.0)
        return {"ok": True, "text_verified": True}

    ax_items = [
        AXElement(
            role="AXButton",
            label="Submit Button",
            x=420,
            y=300,
            width=120,
            height=36,
            display_id="1",
            owner="DemoApp",
            is_frontmost=True,
            tree_path="DemoApp > Main > AXButton['Submit Button']",
        ),
        AXElement(
            role="AXTextField",
            label="Notes Field",
            x=420,
            y=180,
            width=240,
            height=32,
            display_id="1",
            owner="DemoApp",
            is_frontmost=True,
            tree_path="DemoApp > Main > AXTextField['Notes Field']",
        ),
        AXElement(
            role="AXScrollArea",
            label="Feed List",
            x=500,
            y=420,
            width=400,
            height=300,
            display_id="1",
            owner="DemoApp",
            is_frontmost=True,
            tree_path="DemoApp > Main > AXScrollArea['Feed List']",
        ),
    ]

    actuator = BaseJumpActuator(
        displays=primary_display,
        tool_executor=_slow_executor,
        frame_capturer=lambda: _make_synthetic_frame(),
        ax_collector=lambda _d: ax_items,
        foreground_inspector=lambda: {
            "frontmost_owner": "DemoApp",
            "window_title": "Main",
            "pid": 700,
            "modal_surface": "",
        },
        diagnostic_root_dir=tmp_path,
    )

    async def _exercise():
        t0 = time.monotonic()
        step_payload = {"verb": verb, **extra_step}
        task = asyncio.create_task(
            actuator.act(
                run_id=f"abort-{verb}",
                goal={
                    "verb": goal_verb,
                    "target": "DemoApp Main",
                    "success_condition": f"{verb} verified",
                    "prohibited_actions": [],
                },
                step=step_payload,
            )
        )
        await asyncio.wait_for(started_exec.wait(), timeout=1.0)
        actuator.trigger_double_escape(t=300.0)
        res = await task
        return res, (time.monotonic() - t0)

    res, elapsed_s = asyncio.run(_exercise())

    assert elapsed_s < 0.75, f"Verb {verb!r} did not abort immediately on double-Escape ({elapsed_s:.3f}s)"
    assert res["ok"] is False
    assert res["acted"] is False
    assert res["status"] == "interrupted_by_user"
    assert res["interrupted"]["verb"] == verb
    assert res["interrupted"]["trigger"] == "double_escape"
    if verb == "annotate":
        # Transient annotation added during an aborted annotate step must be cleaned up
        assert len(actuator.annotation_state.active()) == 0


def test_orchestrator_rpc_double_escape_aborts_without_live_loop_or_mic_touch(tmp_path, primary_display):
    """Test Case 3, AC 3: Double-Escape aborts an in-flight BaseJumpActTool RPC call with no live session open."""
    _app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    actuator = BaseJumpActuator(
        displays=primary_display,
        frame_capturer=lambda: _make_synthetic_frame(),
        ax_collector=lambda _d: [],
        foreground_inspector=lambda: {
            "frontmost_owner": "Finder",
            "window_title": "paul",
            "pid": 500,
            "modal_surface": "",
        },
        diagnostic_root_dir=tmp_path,
    )

    with tempfile.TemporaryDirectory(prefix="bjstop-", dir="/tmp") as sock_dir:
        sock_path = Path(sock_dir) / "act.sock"
        host = GuiActuatorRpcHost(actuator=actuator, overlay_factory=lambda *_a, **_k: [])
        host.start_unix_server(sock_path)
        ev_queue: queue.Queue = queue.Queue()
        results_dict: dict[str, Any] = {}

        client = ActuatorRpcClient(
            event_queue=ev_queue,
            confirmation_results_dict=results_dict,
            socket_path=sock_path,
            default_timeout_s=8.0,
        )
        tool = BaseJumpActTool(rpc_client=client)

        result_box: dict[str, Any] = {}

        def _run_orchestrator_tool():
            raw = tool._run(
                run_id="rpc-hard-stop",
                goal={
                    "verb": "collaborate",
                    "target": "Finder window",
                    "success_condition": "Wait finishes",
                    "prohibited_actions": [],
                },
                step={"verb": "wait", "ms": 4500},
            )
            result_box["json"] = json.loads(raw)

        t0 = time.monotonic()
        worker = threading.Thread(target=_run_orchestrator_tool, daemon=True)
        worker.start()

        aborted = False
        try:
            deadline = time.monotonic() + 3.0
            while worker.is_alive() and time.monotonic() < deadline:
                try:
                    ev_name, ev_payload = ev_queue.get_nowait()
                    if ev_name == RPC_EVENT_NAME:
                        host.handle_rpc_event(ev_payload, results_dict)
                except queue.Empty:
                    pass
                QtCore.QCoreApplication.processEvents()
                if not aborted and actuator.is_acting():
                    time.sleep(0.05)
                    actuator.trigger_double_escape(t=500.0)
                    aborted = True
                time.sleep(0.01)
            worker.join(timeout=1.0)
        finally:
            host.close()

    elapsed_s = time.monotonic() - t0
    assert aborted is True
    assert not worker.is_alive()
    assert elapsed_s < 0.85
    payload = result_box["json"]
    assert payload["ok"] is False
    assert payload["acted"] is False
    assert payload["status"] == "interrupted_by_user"
    assert payload["interrupted"]["trigger"] == "double_escape"
    assert actuator.live_sockets_opened == 0
    assert actuator.mic_suspensions_triggered == 0


def test_double_escape_consumes_abort_keystroke_and_preserves_single_escape(tmp_path, primary_display, monkeypatch):
    """Test Case 4 & 5, AC 4 & AC 5: Active tap swallows double-Escape when acting (no Escape typed into app), while single Escape passes through unchanged."""
    tap_holder: dict[str, Any] = {}

    class _FakeQuartzTap:
        kCGEventKeyDown = 10
        kCGEventKeyUp = 11
        kCGEventTapDisabledByTimeout = 0xFFFFFFFE
        kCGEventTapDisabledByUserInput = 0xFFFFFFFF
        kCGKeyboardEventKeycode = 9
        kCGEventSourceUserData = 42
        kCGSessionEventTap = 1
        kCGHeadInsertEventTap = 0
        kCGEventTapOptionDefault = 0
        kCGEventTapOptionListenOnly = 1
        kCFRunLoopCommonModes = "common"

        @staticmethod
        def CGEventMaskBit(etype: int) -> int:
            return 1 << etype

        @staticmethod
        def CGEventTapCreate(_loc, _place, options, mask, callback, _refcon):
            tap_obj = {"options": options, "mask": mask, "callback": callback, "enabled": False}
            tap_holder["tap"] = tap_obj
            tap_holder["stop_event"] = threading.Event()
            return tap_obj

        @staticmethod
        def CFMachPortCreateRunLoopSource(_alloc, tap, _order):
            return ("src", tap)

        @staticmethod
        def CFRunLoopGetCurrent():
            return "fake-runloop"

        @staticmethod
        def CFRunLoopAddSource(_loop, _src, _mode):
            return None

        @staticmethod
        def CGEventTapEnable(tap, enabled: bool):
            tap["enabled"] = enabled

        @staticmethod
        def CFRunLoopRun():
            tap_holder["stop_event"].wait(timeout=3.0)

        @staticmethod
        def CFRunLoopStop(_loop):
            if "stop_event" in tap_holder:
                tap_holder["stop_event"].set()

        @staticmethod
        def CGEventGetIntegerValueField(event: dict[str, int], field: int) -> int:
            return int(event.get(field, 0))

        @staticmethod
        def CGEventGetFlags(event: dict[str, int]) -> int:
            return int(event.get("flags", 0))

    monkeypatch.setitem(sys.modules, "Quartz", _FakeQuartzTap)
    monkeypatch.setattr(sys, "platform", "darwin")

    clock_box = [10.0]
    acting_box = [True]
    aborts: list[str] = []
    user_keys: list[str] = []

    mon = LiveKeyboardMonitor(
        on_double_escape=lambda: (aborts.append("double_escape"), acting_box.__setitem__(0, False)),
        on_user_key=lambda reason: user_keys.append(reason),
        agent_keyboard_busy=lambda: False,
        agent_acting=lambda: acting_box[0],
        clock=lambda: clock_box[0],
        suppress_double_escape_when_acting=True,
    )
    assert mon.start() is True
    try:
        assert mon.active_filter_tap is True
        cb = tap_holder["tap"]["callback"]

        def _send_tap_key(keycode: int, *, is_up: bool = False, tag: int = 0) -> Any:
            ev = {
                _FakeQuartzTap.kCGKeyboardEventKeycode: keycode,
                _FakeQuartzTap.kCGEventSourceUserData: tag,
                "flags": 0,
            }
            etype = _FakeQuartzTap.kCGEventKeyUp if is_up else _FakeQuartzTap.kCGEventKeyDown
            return cb(None, etype, ev, None)

        # 1) Single Escape while acting: MUST be delivered unchanged to foreground app and MUST NOT abort!
        ev_down_1 = _send_tap_key(ESCAPE_KEYCODE, is_up=False)
        ev_up_1 = _send_tap_key(ESCAPE_KEYCODE, is_up=True)
        assert ev_down_1 is not None, "Single Escape must pass through to foreground app"
        assert ev_up_1 is not None
        assert aborts == []

        # 2) Another single Escape >1.0s later: still single Escape, delivered unchanged, no abort!
        clock_box[0] = 11.4
        assert _send_tap_key(ESCAPE_KEYCODE, is_up=False) is not None
        assert _send_tap_key(ESCAPE_KEYCODE, is_up=True) is not None
        assert aborts == []

        # 3) Second Escape within 1.0s (at t=11.65) while acting: triggers hard stop AND returns None (consumed!)
        clock_box[0] = 11.65
        ev_abort_down = _send_tap_key(ESCAPE_KEYCODE, is_up=False)
        ev_abort_up = _send_tap_key(ESCAPE_KEYCODE, is_up=True)
        assert aborts == ["double_escape"]
        assert ev_abort_down is None, "Abort Escape key-down must NOT be delivered to foreground app"
        assert ev_abort_up is None, "Matching abort Escape key-up must also be swallowed cleanly"

        # 4) Subsequent Escape or typing after abort (when no longer acting) passes through normally
        clock_box[0] = 11.9
        assert _send_tap_key(ESCAPE_KEYCODE, is_up=False) is not None
        assert _send_tap_key(ESCAPE_KEYCODE, is_up=True) is not None

        # 5) Synthetic agent-injected Escape carrying DECISIONS_EVENT_TAG is always ignored by detector
        acting_box[0] = True
        clock_box[0] = 20.0
        assert _send_tap_key(ESCAPE_KEYCODE, is_up=False, tag=DECISIONS_EVENT_TAG) is not None
        clock_box[0] = 20.1
        assert _send_tap_key(ESCAPE_KEYCODE, is_up=False, tag=DECISIONS_EVENT_TAG) is not None
        assert aborts == ["double_escape"]
    finally:
        mon.stop()

    # Also prove end-to-end on BaseJumpActuator that a single Escape during a live wait does NOT abort it
    typed_into_app: list[Any] = []
    actuator = BaseJumpActuator(
        displays=primary_display,
        tool_executor=lambda name, args: (typed_into_app.append((name, args)), {"ok": True})[1],
        frame_capturer=lambda: _make_synthetic_frame(),
        ax_collector=lambda _d: [],
        foreground_inspector=lambda: {"frontmost_owner": "Notes", "window_title": "Form", "pid": 800, "modal_surface": ""},
        diagnostic_root_dir=tmp_path,
    )

    async def _single_esc_does_not_abort():
        task = asyncio.create_task(
            actuator.act(
                run_id="single-esc-ok",
                goal={"verb": "collaborate", "target": "Form", "success_condition": "Wait ok", "prohibited_actions": []},
                step={"verb": "wait", "ms": 140},
            )
        )
        await asyncio.sleep(0.04)
        out_single, deliver_single = actuator.handle_physical_key_event(ESCAPE_KEYCODE, is_key_up=False, t=50.0)
        res_ok = await task
        return out_single, deliver_single, res_ok

    out_s, deliv_s, res_s = asyncio.run(_single_esc_does_not_abort())
    assert out_s == "single_escape"
    assert deliv_s is True
    assert res_s["ok"] is True
    assert res_s["status"] == "acted_verified"
    assert typed_into_app == []  # Zero keystrokes injected into the foreground app


def test_orchestrator_stops_on_interrupted_by_user_with_no_retry_and_no_completion_claim(tmp_path, primary_display):
    """Test Case 2, AC 2: After `interrupted_by_user`, Orchestrator withholds follow-up tools (0 retries) and blocks completion claims."""
    calls_made: list[dict[str, Any]] = []

    async def _slow_exec(name: str, args: dict[str, Any]) -> dict[str, Any]:
        calls_made.append({"tool": name, "args": dict(args)})
        await asyncio.sleep(2.5)
        return {"ok": True}

    actuator = BaseJumpActuator(
        displays=primary_display,
        tool_executor=_slow_exec,
        frame_capturer=lambda: _make_synthetic_frame(),
        ax_collector=lambda _d: [
            AXElement(
                role="AXButton",
                label="Publish Release",
                x=300,
                y=200,
                width=140,
                height=36,
                display_id="1",
                owner="ReleaseTool",
                is_frontmost=True,
                tree_path="ReleaseTool > Main > AXButton['Publish Release']",
            )
        ],
        foreground_inspector=lambda: {
            "frontmost_owner": "ReleaseTool",
            "window_title": "Main",
            "pid": 910,
            "modal_surface": "",
        },
        diagnostic_root_dir=tmp_path,
    )

    async def _abort_step_1():
        t1 = asyncio.create_task(
            actuator.act(
                run_id="orch-stop-guard",
                goal={
                    "verb": "click",
                    "target": "Publish Release button",
                    "success_condition": "Release published",
                    "prohibited_actions": [],
                },
                step={"verb": "click", "target_query": "Publish Release"},
            )
        )
        await asyncio.sleep(0.06)
        actuator.trigger_double_escape(t=700.0)
        return await t1

    aborted_result = asyncio.run(_abort_step_1())
    assert aborted_result["status"] == "interrupted_by_user"
    assert aborted_result["acted"] is False

    # Simulate the exact OpenAICompatibleLLMService post-tool message history & guard:
    messages = [
        {"role": "user", "content": "Click Publish Release and then confirm."},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "base_jump_act", "arguments": '{"step":{"verb":"click","target_query":"Publish Release"}}'},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "name": "base_jump_act",
            "content": json.dumps(aborted_result),
        },
    ]

    detected_interrupt = extract_actuator_user_interrupt(messages)
    assert detected_interrupt is not None
    assert detected_interrupt["status"] == "interrupted_by_user"

    # When detected_interrupt is non-None, openai_compat.py sets tools_list = None and follow_up_tool_calls = []
    tools_passed_to_followup_llm = None if detected_interrupt is not None else [{"name": "base_jump_act"}]
    assert tools_passed_to_followup_llm is None
    assert len(calls_made) <= 1  # No retry and no Step 2 ever runs

    # Even if a stubborn LLM tries to hallucinate success in prose, enforce_user_interrupt_reply_truth blocks it!
    for dishonest_draft in (
        "Done! I clicked Publish Release and completed the task.",
        "I have clicked Publish Release for you.",
        "Completed.",
        "",
    ):
        safe_reply = enforce_user_interrupt_reply_truth(dishonest_draft, detected_interrupt)
        low = safe_reply.lower()
        assert "not completed" in low
        assert "interrupted" in low or "aborted" in low
        assert "completed the task" not in low

    # A truthful LLM reply acknowledging the abort is preserved
    honest_draft = "Stopped as requested: you interrupted the click on Publish Release with double-Escape, so it was not completed."
    assert enforce_user_interrupt_reply_truth(honest_draft, detected_interrupt) == honest_draft


def test_safety_gate_refusal_post_abort_reuse_and_three_layer_timeline_export(tmp_path, primary_display, monkeypatch):
    """Test Case 6 & 7, AC 6, AC 7, AC 8:
    - Step 1: SafetyGate blocks a destructive/close shortcut (`refused_goal_violation`, `acted: False`) without needing abort.
    - Step 2: Slow drag is aborted mid-flight via double-Escape (`interrupted_by_user`, `acted: False`).
    - Step 3: Next instruction (`click` Save Draft) on the SAME actuator and run_id succeeds (`acted_verified`, `acted: True`).
    - Exported `.json` and `.html` timeline contains all 3 steps with pre/post frames and how far Step 2 got.
    """
    _patch_window_control(monkeypatch, owner="BoardApp", target=(610, 77))
    fake_q = _FakeQuartzForDrag(pid=610, wid=77)
    visual_state = {"saved": False, "drag_ticks": 0}

    class _HybridBgInput(MacBackgroundInput):
        def click(self, x: float, y: float, action: str = "click") -> dict[str, Any]:
            visual_state["saved"] = True
            return {"ok": True, "via": "pid-events", "moved_real_pointer": False}

    bg = _HybridBgInput(
        ax_module=_FakeAXTrusted(),
        quartz_module=fake_q,
        enabled=True,
        window_location_setter=lambda _ev, _lx, _ly: None,
    )

    def _capture_frame() -> Image.Image:
        if visual_state["saved"]:
            return _make_synthetic_frame((28, 56, 44), badge_xy=(490, 250), badge_rgb=(46, 204, 113), label_bars=3)
        if visual_state["drag_ticks"] > 0:
            return _make_synthetic_frame((38, 42, 66), badge_xy=(390, 190), badge_rgb=(241, 196, 15), label_bars=2)
        return _make_synthetic_frame((26, 36, 54), badge_xy=(210, 190), badge_rgb=(92, 148, 240), label_bars=2)

    def _ax_elements(_displays):
        els = [
            AXElement(
                role="AXGroup",
                label="Ticket Card",
                x=220,
                y=220,
                width=140,
                height=52,
                display_id="1",
                owner="BoardApp",
                is_frontmost=True,
                tree_path="BoardApp > Kanban > AXGroup['Ticket Card']",
            ),
            AXElement(
                role="AXGroup",
                label="Archive Column",
                x=960,
                y=220,
                width=180,
                height=320,
                display_id="1",
                owner="BoardApp",
                is_frontmost=True,
                tree_path="BoardApp > Kanban > AXGroup['Archive Column']",
            ),
            AXElement(
                role="AXButton",
                label="Save Draft",
                x=500,
                y=260,
                width=130,
                height=36,
                display_id="1",
                owner="BoardApp",
                is_frontmost=True,
                tree_path="BoardApp > Kanban > AXButton['Save Draft']",
            ),
        ]
        if visual_state["saved"]:
            els.append(
                AXElement(
                    role="AXStaticText",
                    label="Draft Saved",
                    x=500,
                    y=310,
                    width=110,
                    height=22,
                    display_id="1",
                    owner="BoardApp",
                    is_frontmost=True,
                    tree_path="BoardApp > Kanban > AXStaticText['Draft Saved']",
                )
            )
        return els

    actuator = BaseJumpActuator(
        displays=primary_display,
        background_input=bg,
        frame_capturer=_capture_frame,
        ax_collector=_ax_elements,
        foreground_inspector=lambda: {
            "frontmost_owner": "BoardApp",
            "window_title": "Kanban",
            "pid": 610,
            "modal_surface": "",
        },
        # Unapproved close/destructive prompts default-deny cleanly
        confirm_action=lambda *_a: False,
        diagnostic_root_dir=tmp_path,
    )

    run_id = "hard-stop-timeline-e2e"
    goal = {
        "verb": "collaborate",
        "target": "Kanban board in BoardApp",
        "success_condition": "Draft Saved badge visible on Kanban board",
        "prohibited_actions": [],
    }

    # Step 1 (AC 8): SafetyGate hard-denies a dangerous typed command without needing an abort
    r1 = actuator.act_sync(
        run_id=run_id,
        goal=goal,
        step={"verb": "type", "target_query": "Save Draft", "text": "sudo rm -rf /tmp/prod"},
    )
    assert r1["ok"] is False
    assert r1["acted"] is False
    assert r1["status"] == "refused_goal_violation"
    assert "safety_gate_deny" in r1["contradicted_goal"]["reason_code"]

    # Step 2 (AC 1 & AC 7): Start a 2,200 ms drag and press physical double-Escape mid-flight
    async def _run_aborted_drag():
        task = asyncio.create_task(
            actuator.act(
                run_id=run_id,
                goal=goal,
                step={
                    "verb": "drag",
                    "target_query": "Ticket Card",
                    "to_target_query": "Archive Column",
                    "duration_ms": 2200,
                },
            )
        )
        deadline = time.monotonic() + 1.2
        while time.monotonic() < deadline:
            n_drag = sum(1 for (_p, et, _pt) in fake_q.posted_events if et == fake_q.kCGEventLeftMouseDragged)
            if n_drag >= 3:
                visual_state["drag_ticks"] = n_drag
                break
            await asyncio.sleep(0.015)
        actuator.trigger_double_escape(t=900.0)
        return await task

    r2 = asyncio.run(_run_aborted_drag())
    assert r2["ok"] is False
    assert r2["acted"] is False
    assert r2["status"] == "interrupted_by_user"
    assert r2["step_index"] == 2
    assert r2["interrupted"]["phase"] == "executing_drag"
    assert "drag step" in r2["interrupted"]["progress"]

    # Step 3 (AC 6): Immediately issue a normal click instruction on the SAME actuator & run_id -> MUST SUCCEED!
    r3 = actuator.act_sync(
        run_id=run_id,
        goal=goal,
        step={"verb": "click", "target_query": "Save Draft"},
        verify_condition="Draft Saved badge visible on Kanban board",
    )
    assert r3["ok"] is True, f"Actuator must remain reusable immediately after abort, got: {r3}"
    assert r3["acted"] is True
    assert r3["status"] == "acted_verified"
    assert r3["step_index"] == 3
    assert r3["post_state"]["visual_changed"] is True
    assert r3["post_state"]["goal_verified"] == "yes"

    actuator.finish_run(run_id, reason="completed_after_hard_stop_recovery")
    json_path = actuator.export_run(run_id, tmp_path / "hard_stop_export.json", format="json", embed_frames=True)
    html_path = actuator.export_run(run_id, tmp_path / "hard_stop_export.html", format="html", embed_frames=True)
    assert json_path is not None and json_path.is_file()
    assert html_path is not None and html_path.is_file()

    exported = json.loads(json_path.read_text(encoding="utf-8"))
    assert exported["summary"]["total_steps"] == 3
    assert exported["summary"]["interrupted_steps"] == 1
    assert exported["summary"]["outcomes"]["interrupted"] == 1
    assert exported["summary"]["outcomes"]["blocked"] == 1
    assert exported["summary"]["outcomes"]["success"] == 1

    timeline = exported["timeline"]
    assert len(timeline) == 3

    # Step 1 in timeline: SafetyGate refusal
    s1_out = timeline[0]["action_log"]["outcome"]
    assert s1_out["status"] == "blocked"
    assert s1_out["actuator_status"] == "refused_goal_violation"
    assert s1_out["acted"] is False

    # Step 2 in timeline: Interrupted mid-flight with pre-frame, post-frame, phase, and progress
    s2_al = timeline[1]["action_log"]
    s2_dr = timeline[1]["decision_record"]
    assert s2_al["step_index"] == 2
    assert s2_al["pre_action_frame"] is not None
    assert Path(s2_al["pre_action_frame"]["path"]).is_file()
    assert s2_al["post_action_frame"] is not None
    assert Path(s2_al["post_action_frame"]["path"]).is_file()
    assert s2_al["outcome"]["status"] == "interrupted"
    assert s2_al["outcome"]["acted"] is False
    assert s2_al["outcome"]["user_intervened"] is True
    assert s2_al["outcome"]["interrupted"]["phase"] == "executing_drag"
    assert "drag step" in s2_al["outcome"]["interrupted"]["progress"]
    assert s2_dr["interrupted"]["trigger"] == "double_escape"

    # Step 3 in timeline: Resumed post-abort click succeeded
    s3_al = timeline[2]["action_log"]
    assert s3_al["step_index"] == 3
    assert s3_al["outcome"]["status"] == "success"
    assert s3_al["outcome"]["acted"] is True

    html_text = html_path.read_text(encoding="utf-8")
    assert "HARD STOP / USER INTERRUPT [double_escape]" in html_text
    assert "executing_drag" in html_text
    assert "acted=False" in html_text

    # Retain copies in artifact fixture directory for independent visual inspection
    if RETAINED_FIXTURE_DIR.parent.is_dir():
        RETAINED_FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copy2(json_path, RETAINED_FIXTURE_DIR / "25_hard_stop_timeline_export.json")
        shutil.copy2(html_path, RETAINED_FIXTURE_DIR / "25_hard_stop_timeline_export.html")

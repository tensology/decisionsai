"""Verification tests for Base Jump Live actuator latency & step-economy tightening
plus direct macOS Desktop Permissions probing.

Covers Acceptance Criteria 1-7 and Items A-G entirely offline (external network blocked):
1. Per-phase latency breakdown (`phase_timings_ms`) + `warm_state` (`cold` vs `warm`) on every step
   and persisted into `.json` and `.html` timeline exports.
2. Read-only `check` completes in < 1.2 s warm, attempts AX tree + browser tabs first,
   records `tree_attempt` / `tree_tokens`, avoids double-verifier calls, caches `pre_img`,
   and returns distinct `unverified` (never vague `unclear`).
3. Tree-resolvable `click` / `select_browser_tab` completes in < 1.5 s warm.
4. "Make the Mailshot tab (third from left) the active tab in Brave" completes end-to-end
   in <= 3 Orchestrator tool calls starting from wrong foreground app ("Antigravity"),
   preserving concurrent tabs (e.g. Cutroom).
5. Every refusal class carries a structured, machine-readable `next_step` / `recovery_directive`.
6. Repeated-mutation / parallel-desktop guards do not collapse `focus_window` after refusal
   and every block reason names an explicit `Legal next action:`.
7. Empty vision responses trigger a bounded 1-retry (2 attempts max) and then a clean
   labelled refusal (`refused_vision_empty` / `Refused (vision_empty_response)`), never blank
   success or `unclear`.
"""

from __future__ import annotations

import json
from pathlib import Path
import socket
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from PIL import Image, ImageDraw
import pytest

from distr.core.agent.services.live.actuator import BaseJumpActuator
from distr.core.agent.services.live.actuator_ipc import ActuatorRpcClient
from distr.core.agent.services.live.browser_tabs import Tab
from distr.core.agent.services.live.live_control import WindowControl
from distr.core.agent.services.live.target_resolver import AXElement
from distr.core.agent.services.llm.computer_use_guard import build_computer_use_execution_decisions
from distr.core.agent.services.llm.tool_execution_policy import (
    remember_successful_tool_call,
    tool_execution_block_reason,
)
from distr.core.agent.tools.input.base_jump_act import BaseJumpActTool
from distr.core.agent.tools.vision.screenshot_analyzer import ScreenshotAnalyzerTool
from distr.core.agent.tools.vision.vision_analyzer import VisionAnalyzerTool
from distr.core.macos_permissions import (
    PRIVACY_PANES,
    direct_permission_items,
    user_facing_permission_items,
)
from distr.core.safety.acting_lease import desktop_acting_lease
from distr.gui.oracle.live_panel import LiveDisplayOption


REQUIRED_PHASE_KEYS = {
    "precondition_and_foreground_ms",
    "frame_capture_ms",
    "tree_acquisition_and_serialization_ms",
    "vision_grounder_ms",
    "safety_gate_ms",
    "dispatch_ms",
    "post_action_settle_ms",
    "verifier_ms",
    "total_ms",
}


@pytest.fixture(autouse=True)
def _block_external_network(monkeypatch: pytest.MonkeyPatch):
    desktop_acting_lease.force_release(reason="test_setup")
    orig_create_conn = socket.create_connection

    def _guarded_create_conn(address: Any, *args: Any, **kwargs: Any) -> Any:
        host = address[0] if isinstance(address, tuple) and address else str(address)
        if host not in {"127.0.0.1", "localhost", "::1"}:
            raise AssertionError(f"Blocked external network call in offline test to {address!r}")
        return orig_create_conn(address, *args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", _guarded_create_conn)
    monkeypatch.setattr(
        "websockets.asyncio.client.connect",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Live S2S WebSocket blocked in offline test")),
    )
    yield
    desktop_acting_lease.force_release(reason="test_teardown")


def _make_display() -> LiveDisplayOption:
    return LiveDisplayOption(
        display_id="1",
        name="Built-in Retina Display",
        width=1440,
        height=900,
        x=0,
        y=0,
        scale_factor=2.0,
        is_primary=True,
    )


def _synthetic_frame(badge: str = "A") -> Image.Image:
    bg = (28, 34, 52) if badge == "A" else (46, 58, 86)
    img = Image.new("RGB", (640, 400), color=bg)
    draw = ImageDraw.Draw(img)
    rect_color = (235, 130, 45) if badge != "A" else (55, 115, 220)
    draw.rectangle((40, 40, 560, 260), fill=rect_color)
    draw.text((60, 88), f"Frame {badge}", fill=(255, 255, 255))
    return img


class _FakeBackgroundInput:
    def __init__(self, *, target: tuple[int, int] = (4242, 101), owner: str = "Brave Browser", on_click: Any = None) -> None:
        self.bound_window: Any = target
        self._target = target
        self._owner = owner
        self._on_click = on_click
        self.clicks: list[tuple[int, int, str]] = []

    def available(self) -> bool:
        return True

    def window_at(self, _x: int, _y: int) -> tuple[int, int, str]:
        return (self._target[0], self._target[1], self._owner)

    def click(self, x: int, y: int, action: str = "click") -> dict[str, Any]:
        self.clicks.append((int(x), int(y), str(action)))
        if callable(self._on_click):
            self._on_click(int(x), int(y), str(action))
        return {"ok": True}

    def keyboard(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "action": action, "args": dict(args)}

    def scroll(self, x: int, y: int, direction: str, amount: int) -> dict[str, Any]:
        return {"ok": True}


def _patch_window_control(monkeypatch: pytest.MonkeyPatch, owner: str = "Brave Browser", target: tuple[int, int] = (4242, 101)) -> None:
    monkeypatch.setattr(WindowControl, "windows", lambda self: iter([(target, owner)]))
    monkeypatch.setattr(WindowControl, "signature", lambda self: None)
    monkeypatch.setattr(WindowControl, "safe", lambda self: True)


def _assert_has_phase_timings(res: dict[str, Any]) -> dict[str, float]:
    telemetry = res.get("telemetry")
    assert isinstance(telemetry, dict), f"Missing telemetry on result: {res}"
    timings = telemetry.get("phase_timings_ms")
    assert isinstance(timings, dict), f"Missing phase_timings_ms in telemetry: {telemetry}"
    assert REQUIRED_PHASE_KEYS.issubset(set(timings.keys())), (
        f"Missing phase keys: {REQUIRED_PHASE_KEYS - set(timings.keys())}"
    )
    for k in REQUIRED_PHASE_KEYS:
        val = timings[k]
        assert isinstance(val, (int, float)) and val >= 0.0, f"Invalid timing {k}={val!r}"
    assert telemetry.get("warm_state") in {"cold", "warm"}
    assert isinstance(telemetry.get("cold_start"), bool)
    return timings


# ---------------------------------------------------------------------------
# AC 1 + Item A + Item G: Phase-level latency instrumentation & cold/warm pre-warm
# ---------------------------------------------------------------------------


def test_phase_timings_cold_vs_warm_and_timeline_export(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_window_control(monkeypatch, owner="Brave Browser")
    state = {"badge": "A"}
    bg = _FakeBackgroundInput(on_click=lambda *_: state.__setitem__("badge", "B"))
    elems = [
        AXElement(
            role="AXButton",
            label="Archive",
            x=165,
            y=96,
            width=90,
            height=32,
            display_id="1",
            owner="Brave Browser",
            is_frontmost=True,
            tree_path='Brave Browser > Window "Mailshot" > AXButton "Archive"',
        )
    ]
    actuator = BaseJumpActuator(
        displays=(_make_display(),),
        background_input=bg,
        ax_collector=lambda _d: list(elems),
        vision_caller=lambda _img, _p: '{"found": false}',
        frame_capturer=lambda: {"pil_image": _synthetic_frame(badge=state["badge"])},
        foreground_inspector=lambda: {
            "frontmost_owner": "Brave Browser",
            "window_title": "Mailshot",
            "pid": 4242,
            "modal_surface": "",
        },
        diagnostic_root_dir=tmp_path / "runs",
        auto_start_keyboard_monitor=False,
    )

    goal = {
        "verb": "click",
        "target": "Archive button in Brave Browser",
        "success_condition": "Archive button clicked",
        "prohibited_actions": [],
    }
    res_cold = actuator.act_sync(
        run_id="phase-run-01",
        goal=goal,
        step={"verb": "click", "target_query": "Archive", "role_hint": "button"},
    )
    assert res_cold["ok"] is True
    assert res_cold["status"] == "acted_verified"
    cold_timings = _assert_has_phase_timings(res_cold)
    assert res_cold["telemetry"]["warm_state"] == "cold"
    assert res_cold["telemetry"]["cold_start"] is True
    assert cold_timings["total_ms"] > 0.0

    # Calling warm() transitions actuator to warm, so Step 2 reports warm_state="warm"
    actuator.warm()
    res_warm = actuator.act_sync(
        run_id="phase-run-01",
        goal=goal,
        step={"verb": "check", "target_query": "Is the Archive button visible?"},
    )
    assert res_warm["ok"] is True
    _assert_has_phase_timings(res_warm)
    assert res_warm["telemetry"]["warm_state"] == "warm"
    assert res_warm["telemetry"]["cold_start"] is False

    # Export JSON and HTML timeline and confirm phase_timings_ms + warm_state are recorded
    json_out = actuator.export_run("phase-run-01", tmp_path / "phase.json", format="json", embed_frames=False)
    html_out = actuator.export_run("phase-run-01", tmp_path / "phase.html", format="html", embed_frames=False)
    assert json_out is not None and json_out.exists()
    assert html_out is not None and html_out.exists()

    exported = json.loads(json_out.read_text(encoding="utf-8"))
    assert len(exported["timeline"]) == 2
    step1_timing = exported["timeline"][0]["action_log"]["timing"]
    step2_timing = exported["timeline"][1]["action_log"]["timing"]
    assert step1_timing["warm_state"] == "cold"
    assert step2_timing["warm_state"] == "warm"
    assert REQUIRED_PHASE_KEYS.issubset(set(step1_timing["phase_timings_ms"].keys()))
    html_text = html_out.read_text(encoding="utf-8")
    assert "Phase timings:" in html_text
    assert "cold" in html_text and "warm" in html_text

    # Separate pre-warmed actuator starts warm on Step 1 immediately
    actuator2 = BaseJumpActuator(
        displays=(_make_display(),),
        background_input=bg,
        ax_collector=lambda _d: list(elems),
        vision_caller=lambda _img, _p: '{"found": false}',
        frame_capturer=lambda: {"pil_image": _synthetic_frame(badge="A")},
        foreground_inspector=lambda: {
            "frontmost_owner": "Brave Browser",
            "window_title": "Mailshot",
            "pid": 4242,
            "modal_surface": "",
        },
        diagnostic_root_dir=tmp_path / "runs2",
        auto_start_keyboard_monitor=False,
    )
    warm_report = actuator2.warm()
    assert warm_report["warmed"] is True
    assert warm_report["warm_duration_ms"] >= 0.0
    res_prewarmed = actuator2.act_sync(
        run_id="phase-run-02",
        goal={"verb": "check", "target": "Archive button", "success_condition": "Checked"},
        step={"verb": "check", "target_query": "Is Archive visible?"},
    )
    _assert_has_phase_timings(res_prewarmed)
    assert res_prewarmed["telemetry"]["warm_state"] == "warm"
    assert res_prewarmed["telemetry"]["cold_start"] is False


# ---------------------------------------------------------------------------
# AC 2 + Item B + Item C: Tree-first check (< 1.2 s warm), single look, distinct unverified
# ---------------------------------------------------------------------------


def test_readonly_check_is_tree_first_under_1200ms_single_capture_and_distinct_unverified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_window_control(monkeypatch, owner="Brave Browser")
    capture_count = {"n": 0}
    vision_calls = {"n": 0}
    verifier_calls = {"n": 0}

    tabs = [
        Tab(target=(4242, 101), title="Decisions Cutroom", point=(120, 22), selected=False),
        Tab(target=(4242, 101), title="GitHub Pull Requests", point=(300, 22), selected=False),
        Tab(target=(4242, 101), title="Mailshot - Inbox", point=(480, 22), selected=True),
    ]
    monkeypatch.setattr(
        "distr.core.agent.services.live.browser_tabs.read_tabs",
        lambda _ctrl, browser="": list(tabs) if (not browser or "brave" in browser.lower()) else [],
    )
    monkeypatch.setattr(
        "distr.core.agent.services.live.actuator.read_tabs",
        lambda _ctrl, browser="": list(tabs) if (not browser or "brave" in browser.lower()) else [],
    )

    elems = [
        AXElement(
            role="AXRadioButton",
            label="Mailshot - Inbox",
            x=480,
            y=22,
            width=160,
            height=28,
            display_id="1",
            owner="Brave Browser",
            is_frontmost=True,
            tree_path='Brave Browser > Window > AXTabGroup > AXRadioButton "Mailshot - Inbox"',
        )
    ]

    def _vision_caller(_img: Any, prompt: str) -> str:
        vision_calls["n"] += 1
        if "banner color" in prompt.lower():
            return '{"answer": "yes", "detail": "Top banner is navy blue."}'
        return '{"answer": "unclear", "detail": "Blurry region"}'

    def _verifier_caller(*_args: Any, **_kwargs: Any) -> str:
        verifier_calls["n"] += 1
        return '{"answer": "yes", "detail": "should not run on check"}'

    def _capturer() -> dict[str, Any]:
        capture_count["n"] += 1
        return {"pil_image": _synthetic_frame()}

    actuator = BaseJumpActuator(
        displays=(_make_display(),),
        background_input=_FakeBackgroundInput(),
        ax_collector=lambda _d: list(elems),
        vision_caller=_vision_caller,
        verifier_caller=_verifier_caller,
        frame_capturer=_capturer,
        foreground_inspector=lambda: {
            "frontmost_owner": "Brave Browser",
            "window_title": "Mailshot - Inbox - Brave",
            "pid": 4242,
            "modal_surface": "",
        },
        diagnostic_root_dir=tmp_path / "runs",
        auto_start_keyboard_monitor=False,
    )
    actuator.warm()
    capture_count["n"] = 0

    # 1) Tree-resolvable check: 0 vision calls, >0 tree tokens, 1 frame capture, 0 verifier calls, < 1.2s
    res_tree = actuator.act_sync(
        run_id="check-tree-01",
        goal={"verb": "check", "target": "Active tab in Brave Browser", "success_condition": "Tab checked"},
        step={"verb": "check", "target_query": "Which tab is active in Brave Browser?"},
    )
    timings = _assert_has_phase_timings(res_tree)
    assert res_tree["ok"] is True
    assert res_tree["status"] == "acted_verified"
    assert res_tree["targeting_source"] == "tree"
    assert res_tree["telemetry"]["tree_tokens"] > 0
    assert res_tree["telemetry"]["tree_attempt"]["attempted"] is True
    assert res_tree["telemetry"]["actuator_vision_tokens_in"] == 0
    assert vision_calls["n"] == 0
    assert verifier_calls["n"] == 0
    assert timings["verifier_ms"] == 0.0
    assert timings["total_ms"] < 1200.0
    assert capture_count["n"] == 1
    assert "Mailshot - Inbox" in res_tree["post_state"]["detail"]

    # 2) Visual-attribute check: attempts tree first, falls back to vision reusing cached pre_img (still 1 capture, 0 verifier!)
    capture_count["n"] = 0
    res_visual = actuator.act_sync(
        run_id="check-vis-01",
        goal={"verb": "check", "target": "Top banner color", "success_condition": "Color checked"},
        step={"verb": "check", "target_query": "What is the top banner color?"},
    )
    vis_timings = _assert_has_phase_timings(res_visual)
    assert res_visual["ok"] is True
    assert res_visual["targeting_source"] == "vision"
    assert res_visual["telemetry"]["tree_tokens"] > 0
    assert res_visual["telemetry"]["tree_attempt"]["attempted"] is True
    assert res_visual["telemetry"]["tree_attempt"]["fallback_reason"] != ""
    assert vision_calls["n"] == 1
    assert verifier_calls["n"] == 0
    assert vis_timings["verifier_ms"] == 0.0
    assert capture_count["n"] == 1

    # 3) Unresolvable visual check -> distinct status="unverified" with unverified_reason (never "unclear")
    res_unver = actuator.act_sync(
        run_id="check-unver-01",
        goal={"verb": "check", "target": "Tiny watermark", "success_condition": "Checked"},
        step={"verb": "check", "target_query": "What pixel color is behind the icon?"},
    )
    _assert_has_phase_timings(res_unver)
    assert res_unver["ok"] is False
    assert res_unver["status"] == "unverified"
    assert res_unver["post_state"]["goal_verified"] == "unverified"
    assert res_unver["post_state"]["unverified_reason"] != ""
    assert res_unver["post_state"]["do_not_blind_retry"] is True


# ---------------------------------------------------------------------------
# AC 3: Tree-resolvable click / navigate (< 1.5 s warm)
# ---------------------------------------------------------------------------


def test_tree_resolvable_click_completes_under_1500ms_warm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_window_control(monkeypatch, owner="Brave Browser")
    badge = {"v": "A"}
    elems = [
        AXElement(
            role="AXButton",
            label="Send Reply",
            x=500,
            y=320,
            width=110,
            height=36,
            display_id="1",
            owner="Brave Browser",
            is_frontmost=True,
            tree_path='Brave Browser > Window "Mailshot" > AXButton "Send Reply"',
        )
    ]
    actuator = BaseJumpActuator(
        displays=(_make_display(),),
        background_input=_FakeBackgroundInput(on_click=lambda *_: badge.__setitem__("v", "B")),
        ax_collector=lambda _d: list(elems),
        vision_caller=lambda _img, _p: (_ for _ in ()).throw(AssertionError("Vision must not run when tree uniquely matches")),
        frame_capturer=lambda: {"pil_image": _synthetic_frame(badge=badge["v"])},
        foreground_inspector=lambda: {
            "frontmost_owner": "Brave Browser",
            "window_title": "Mailshot",
            "pid": 4242,
            "modal_surface": "",
        },
        diagnostic_root_dir=tmp_path / "runs",
        auto_start_keyboard_monitor=False,
    )
    actuator.warm()

    res = actuator.act_sync(
        run_id="fast-click-01",
        goal={"verb": "click", "target": "Send Reply button in Brave Browser", "success_condition": "Reply sent"},
        step={"verb": "click", "target_query": "Send Reply", "role_hint": "button"},
    )
    timings = _assert_has_phase_timings(res)
    assert res["ok"] is True
    assert res["status"] == "acted_verified"
    assert res["targeting_source"] == "tree"
    assert res["telemetry"]["tree_tokens"] > 0
    assert timings["vision_grounder_ms"] == 0.0
    assert timings["total_ms"] < 1500.0


# ---------------------------------------------------------------------------
# AC 4 + AC 5 + AC 6 (Items D & E):
# "Make the Mailshot tab (third from left) the active tab in Brave"
# in <= 3 Orchestrator tool calls starting from wrong foreground app ("Antigravity")
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mailshot_third_tab_in_brave_end_to_end_in_3_orchestrator_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_window_control(monkeypatch, owner="Brave Browser")
    fg_state = {"owner": "Antigravity", "title": "DecisionsAI - Antigravity"}
    tabs_state = [
        {"title": "Decisions Cutroom", "url": "http://127.0.0.1:8765/development/boards/decisions/55/plan/?cutroom=1", "point": (120, 22), "selected": True},
        {"title": "GitHub Issues", "url": "https://github.com/tensology/issues", "point": (300, 22), "selected": False},
        {"title": "Mailshot - Inbox", "url": "https://mailshot.tensology.com/inbox", "point": (480, 22), "selected": False},
        {"title": "Reference Docs", "url": "https://docs.example.com", "point": (660, 22), "selected": False},
    ]

    def _fake_read_tabs(_ctrl: Any, browser: str = "") -> list[Tab]:
        if browser and "brave" not in browser.lower():
            return []
        return [
            Tab(
                target=(4242, 101),
                title=t["title"],
                point=t["point"],
                selected=bool(t["selected"]),
            )
            for t in tabs_state
        ]

    def _fake_activate(self_ctrl: WindowControl, name: str) -> dict[str, Any]:
        self_ctrl.target = (4242, 101)
        fg_state["owner"] = "Brave Browser" if "brave" in name.lower() else name
        fg_state["title"] = "Decisions Cutroom - Brave"
        return {
            "ok": True,
            "bound": True,
            "activated": True,
            "target": {"pid": 4242, "window_id": 101, "owner": fg_state["owner"]},
        }

    def _on_tab_click(x: int, y: int, _kind: str) -> None:
        for item in tabs_state:
            item["selected"] = item["point"] == (x, y)
            if item["selected"]:
                fg_state["owner"] = "Brave Browser"
                fg_state["title"] = f"{item['title']} - Brave"

    monkeypatch.setattr("distr.core.agent.services.live.browser_tabs.read_tabs", _fake_read_tabs)
    monkeypatch.setattr("distr.core.agent.services.live.actuator.read_tabs", _fake_read_tabs)
    monkeypatch.setattr(WindowControl, "activate", _fake_activate)

    actuator = BaseJumpActuator(
        displays=(_make_display(),),
        background_input=_FakeBackgroundInput(on_click=_on_tab_click),
        ax_collector=lambda _d: [
            AXElement(
                role="AXRadioButton",
                label=t["title"],
                x=t["point"][0],
                y=t["point"][1],
                width=160,
                height=28,
                display_id="1",
                owner="Brave Browser",
                is_frontmost=(fg_state["owner"] == "Brave Browser"),
                tree_path=f'Brave Browser > Window > AXTabGroup > AXRadioButton "{t["title"]}"',
            )
            for t in tabs_state
        ],
        vision_caller=lambda _img, _p: '{"found": false}',
        frame_capturer=lambda: {"pil_image": _synthetic_frame(badge="M" if tabs_state[2]["selected"] else "A")},
        foreground_inspector=lambda: {
            "frontmost_owner": fg_state["owner"],
            "window_title": fg_state["title"],
            "pid": 4242,
            "modal_surface": "",
        },
        diagnostic_root_dir=tmp_path / "runs",
        auto_start_keyboard_monitor=False,
    )
    actuator.warm()
    tool = BaseJumpActTool(rpc_client=ActuatorRpcClient(inprocess_actuator=actuator))

    owner = SimpleNamespace(_messages=[{"role": "user", "content": "Make the Mailshot tab (third from left) the active tab in Brave Browser"}])
    user_msg = "Make the Mailshot tab (third from left) the active tab in Brave Browser"
    goal = {
        "verb": "navigate",
        "target": "Mailshot tab (third from left) in Brave Browser",
        "success_condition": "Mailshot tab is active in Brave Browser",
        "prohibited_actions": ["close tab"],
    }

    orchestrator_calls = 0

    # --- CALL 1: Orchestrator attempts tab selection while Antigravity is frontmost ---
    call1_args = {
        "run_id": "brave-mailshot-tight-01",
        "goal": goal,
        "step": {
            "verb": "select_browser_tab",
            "target_query": "Mailshot tab (third from left)",
            "expected_window_owner": "Brave Browser",
        },
        "verify_condition": "Mailshot tab is active in Brave Browser",
    }
    assert tool_execution_block_reason(owner, "base_jump_act", call1_args, user_msg) == ""
    orchestrator_calls += 1
    raw1 = await tool._arun(**call1_args)
    remember_successful_tool_call(owner, "base_jump_act", call1_args, user_msg, raw1)
    res1 = json.loads(raw1)

    _assert_has_phase_timings(res1)
    assert res1["ok"] is False
    assert res1["status"] == "refused_disagreement"
    assert res1["disagreement"]["reason"] == "unexpected_foreground_window"
    # Refusal must NOT have poisoned owner._tool_execution_policy_state!
    policy_state = getattr(owner, "_tool_execution_policy_state", {})
    assert len(policy_state.get("scopes", set())) == 0
    # Refusal MUST carry actionable machine-readable next_step pointing to focus_window Brave Browser
    next_step = res1.get("next_step")
    assert isinstance(next_step, dict)
    assert next_step["action"] == "call_tool"
    assert next_step["tool"] == "base_jump_act"
    assert next_step["arguments"]["step"]["verb"] == "focus_window"
    assert next_step["arguments"]["step"]["target_query"] == "Brave Browser"

    # --- CALL 2: Orchestrator executes the directed focus_window step ---
    call2_args = dict(next_step["arguments"])
    block2 = tool_execution_block_reason(owner, "base_jump_act", call2_args, user_msg)
    assert block2 == "", f"Directed focus_window must not be blocked: {block2}"
    orchestrator_calls += 1
    raw2 = await tool._arun(**call2_args)
    remember_successful_tool_call(owner, "base_jump_act", call2_args, user_msg, raw2)
    res2 = json.loads(raw2)

    _assert_has_phase_timings(res2)
    assert res2["ok"] is True
    assert res2["status"] == "acted_verified"
    assert fg_state["owner"] == "Brave Browser"

    # --- CALL 3: Orchestrator executes then_retry_step to activate Mailshot (3rd tab) ---
    call3_args = {
        "run_id": "brave-mailshot-tight-01",
        "goal": goal,
        "step": dict(next_step["then_retry_step"]),
        "verify_condition": "Mailshot tab is active in Brave Browser",
    }
    block3 = tool_execution_block_reason(owner, "base_jump_act", call3_args, user_msg)
    assert block3 == "", f"Follow-up tab selection after focus_window must not be collapsed: {block3}"
    orchestrator_calls += 1
    raw3 = await tool._arun(**call3_args)
    remember_successful_tool_call(owner, "base_jump_act", call3_args, user_msg, raw3)
    res3 = json.loads(raw3)

    timings3 = _assert_has_phase_timings(res3)
    assert res3["ok"] is True
    assert res3["status"] == "acted_verified"
    assert res3["post_state"]["goal_verified"] == "yes"
    assert timings3["total_ms"] < 1500.0
    assert orchestrator_calls <= 3
    assert tabs_state[2]["selected"] is True
    # Concurrent Cutroom tab (#1) preserved intact, merely deselected
    assert "?cutroom=1" in tabs_state[0]["url"]

    # If the orchestrator accidentally repeats the exact same already-verified call a 4th time,
    # it IS blocked AND the block reason explicitly names a legal next action (AC 6)!
    block4 = tool_execution_block_reason(owner, "base_jump_act", call3_args, user_msg)
    assert block4 != ""
    assert "Legal next action:" in block4


# ---------------------------------------------------------------------------
# AC 5 + AC 6: Refusal directives across all refusal types & guard legal alternatives
# ---------------------------------------------------------------------------


def test_every_refusal_class_carries_structured_next_step_and_guards_name_legal_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_window_control(monkeypatch, owner="Brave Browser")
    ambig_elems = [
        AXElement(
            role="AXButton",
            label="Delete",
            x=140,
            y=114,
            width=80,
            height=28,
            display_id="1",
            owner="Brave Browser",
            is_frontmost=True,
            tree_path='Brave Browser > Row 1 > AXButton "Delete"',
        ),
        AXElement(
            role="AXButton",
            label="Delete",
            x=140,
            y=174,
            width=80,
            height=28,
            display_id="1",
            owner="Brave Browser",
            is_frontmost=True,
            tree_path='Brave Browser > Row 2 > AXButton "Delete"',
        ),
    ]
    actuator = BaseJumpActuator(
        displays=(_make_display(),),
        background_input=_FakeBackgroundInput(),
        ax_collector=lambda _d: list(ambig_elems),
        vision_caller=lambda _img, _p: '{"found": false}',
        frame_capturer=lambda: {"pil_image": _synthetic_frame()},
        foreground_inspector=lambda: {
            "frontmost_owner": "Brave Browser",
            "window_title": "Items",
            "pid": 4242,
            "modal_surface": "",
        },
        diagnostic_root_dir=tmp_path / "runs",
        auto_start_keyboard_monitor=False,
    )
    actuator.warm()

    # 1) refused_goal_violation (click when goal verb is draw)
    r_goal = actuator.act_sync(
        run_id="refusal-goal",
        goal={"verb": "draw", "target": "Arrow on button", "success_condition": "Annotated"},
        step={"verb": "click", "target_query": "Delete"},
    )
    _assert_has_phase_timings(r_goal)
    assert r_goal["status"] == "refused_goal_violation"
    assert isinstance(r_goal.get("next_step"), dict) and r_goal["next_step"].get("action")

    # 2) refused_ambiguous
    r_ambig = actuator.act_sync(
        run_id="refusal-ambig",
        goal={"verb": "click", "target": "Delete button in Brave Browser", "success_condition": "Deleted"},
        step={"verb": "click", "target_query": "Delete", "role_hint": "button"},
    )
    _assert_has_phase_timings(r_ambig)
    assert r_ambig["status"] == "refused_ambiguous"
    assert isinstance(r_ambig.get("next_step"), dict)
    assert "@t1" in json.dumps(r_ambig["next_step"])

    # 3) refused_missing
    r_miss = actuator.act_sync(
        run_id="refusal-miss",
        goal={"verb": "click", "target": "Nonexistent Quantum Widget", "success_condition": "Clicked"},
        step={"verb": "click", "target_query": "Nonexistent Quantum Widget"},
    )
    _assert_has_phase_timings(r_miss)
    assert r_miss["status"] == "refused_missing"
    assert isinstance(r_miss.get("next_step"), dict) and r_miss["next_step"].get("action")

    # 4) Parallel desktop single-action guard names legal_next_action while keeping exact legacy reason
    calls = [
        {"id": "c1", "function": {"name": "base_jump_act", "arguments": '{"run_id":"r1","step":{"verb":"click"}}'}},
        {"id": "c2", "function": {"name": "base_jump_act", "arguments": '{"run_id":"r1","step":{"verb":"type"}}'}},
    ]
    decisions = build_computer_use_execution_decisions(calls)
    assert decisions[0]["allow"] is True
    assert decisions[1]["allow"] is False
    assert decisions[1]["reason"] == "blocked_by_computer_use_single_action_rule"
    assert "Legal next action:" in decisions[1]["legal_next_action"]


# ---------------------------------------------------------------------------
# AC 7 + Item F: Vision path resilience (bounded 1-retry -> labelled refusal)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_empty_vision_response_bounded_retry_and_labelled_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_window_control(monkeypatch, owner="Brave Browser")
    # 1) BaseJumpActuator: transient empty on attempt 1 recovers on attempt 2
    transient_attempts = {"n": 0}

    def _transient_vision(_img: Any, _prompt: str) -> str:
        transient_attempts["n"] += 1
        if transient_attempts["n"] == 1:
            return "   "
        return '{"found": true, "status": "unique", "x": 320, "y": 200, "width": 40, "height": 40, "confidence": 0.92, "label": "Icon Gear"}'

    badge = {"v": "A"}
    actuator_recover = BaseJumpActuator(
        displays=(_make_display(),),
        background_input=_FakeBackgroundInput(on_click=lambda *_: badge.__setitem__("v", "B")),
        ax_collector=lambda _d: [],
        vision_caller=_transient_vision,
        frame_capturer=lambda: {"pil_image": _synthetic_frame(badge=badge["v"])},
        foreground_inspector=lambda: {
            "frontmost_owner": "Brave Browser",
            "window_title": "Settings",
            "pid": 4242,
            "modal_surface": "",
        },
        diagnostic_root_dir=tmp_path / "runs_rec",
        auto_start_keyboard_monitor=False,
    )
    actuator_recover.warm()
    res_rec = await actuator_recover.act(
        run_id="vis-recover-01",
        goal={"verb": "click", "target": "Icon Gear", "success_condition": "Gear opened"},
        step={"verb": "click", "target_query": "Icon Gear"},
    )
    assert transient_attempts["n"] == 2
    assert res_rec["ok"] is True
    assert res_rec["targeting_source"] == "vision"

    # 2) BaseJumpActuator: persistent empty stops at 3 attempts (2 bounded retries per AC E) -> status="vision_unavailable"
    persistent_attempts = {"n": 0}

    def _empty_vision(_img: Any, _prompt: str) -> str:
        persistent_attempts["n"] += 1
        return ""

    actuator_empty = BaseJumpActuator(
        displays=(_make_display(),),
        background_input=_FakeBackgroundInput(),
        ax_collector=lambda _d: [],
        vision_caller=_empty_vision,
        frame_capturer=lambda: {"pil_image": _synthetic_frame()},
        foreground_inspector=lambda: {
            "frontmost_owner": "Brave Browser",
            "window_title": "Settings",
            "pid": 4242,
            "modal_surface": "",
        },
        diagnostic_root_dir=tmp_path / "runs_empty",
        auto_start_keyboard_monitor=False,
    )
    actuator_empty.warm()
    res_empty_click = await actuator_empty.act(
        run_id="vis-empty-click",
        goal={"verb": "click", "target": "Unlabeled Canvas Dot", "success_condition": "Clicked"},
        step={"verb": "click", "target_query": "Unlabeled Canvas Dot"},
    )
    _assert_has_phase_timings(res_empty_click)
    assert persistent_attempts["n"] == 3
    assert res_empty_click["ok"] is False
    assert res_empty_click["passed"] is False
    assert res_empty_click["status"] == "vision_unavailable"
    assert res_empty_click["failed_phase"] == "vision_grounder"
    assert res_empty_click["vision_error"]["attempts"] == 3
    assert res_empty_click["vision_error"]["retries"] == 2
    assert isinstance(res_empty_click.get("next_step"), dict)

    # Also verify read-only visual check with persistent empty vision returns vision_unavailable (never "unclear" or success!)
    persistent_attempts["n"] = 0
    res_empty_check = await actuator_empty.act(
        run_id="vis-empty-check",
        goal={"verb": "check", "target": "Banner color", "success_condition": "Checked"},
        step={"verb": "check", "target_query": "What color is the gradient background?"},
    )
    _assert_has_phase_timings(res_empty_check)
    assert persistent_attempts["n"] == 3
    assert res_empty_check["ok"] is False
    assert res_empty_check["passed"] is False
    assert res_empty_check["status"] == "vision_unavailable"
    assert res_empty_check["failed_phase"] == "vision_observation"
    assert res_empty_check["post_state"]["goal_verified"] != "unclear"

    # 3) ScreenshotAnalyzerTool & VisionAnalyzerTool bounded 2-retry (3 attempts) -> vision_unavailable refusal
    img_path = tmp_path / "sample.png"
    _synthetic_frame().save(img_path)

    http_calls = {"va": 0, "sa": 0}

    def _empty_openrouter_post(bucket: str):
        def _post(_url: str, **_kwargs: Any) -> Any:
            http_calls[bucket] += 1
            return SimpleNamespace(
                status_code=200,
                text='{"choices":[{"finish_reason":"stop","message":{"content":""}}]}',
                json=lambda: {"choices": [{"finish_reason": "stop", "message": {"content": ""}}]},
            )
        return _post

    fake_settings = {
        "vision_llm_provider": "OpenRouter",
        "vision_llm_model": "qwen/qwen2.5-vl-72b-instruct",
        "openrouter_key": "test-offline-key",
    }
    with (
        patch("distr.core.settings.load_settings_from_db", return_value=fake_settings),
        patch("requests.post", side_effect=_empty_openrouter_post("va")),
    ):
        va_out = await VisionAnalyzerTool()._arun(file_path=str(img_path), prompt="What window is frontmost?")
    assert http_calls["va"] == 3
    assert va_out.startswith("Refused (vision_unavailable;")
    assert "Legal next action:" in va_out

    with (
        patch("distr.core.settings.load_settings_from_db", return_value=fake_settings),
        patch(
            "distr.core.agent.tools.vision.screenshot_analyzer.capture_screenshot",
            side_effect=lambda dst, _reg="": (_synthetic_frame().save(dst) is None),
        ),
        patch("requests.post", side_effect=_empty_openrouter_post("sa")),
    ):
        sa_out = await ScreenshotAnalyzerTool()._arun(prompt="What window is frontmost?", region="window")
    assert http_calls["sa"] == 3
    assert sa_out.startswith("Refused (vision_unavailable;")
    assert "Legal next action:" in sa_out


# ---------------------------------------------------------------------------
# Desktop Permissions direct probes & backward compatibility
# ---------------------------------------------------------------------------


def test_macos_permissions_direct_items_and_tcc_host_identity() -> None:
    sample_report = {
        "supported": True,
        "platform": "Darwin",
        "python_executable": "/Users/demo/.virtualenvs/decisions/bin/python",
        "tcc_host": {
            "python_executable": "/Users/demo/.virtualenvs/decisions/bin/python",
            "app_bundle": "/Applications/Antigravity.app",
            "toggle_label": "/Applications/Antigravity.app",
        },
        "items": [
            {
                "id": "python_screen_recording",
                "title": "Screen Recording",
                "ok": True,
                "detail": "Enabled for this process.",
                "settings_pane": "screen_recording",
                "can_prompt": True,
                "prompt_target": "screen_recording",
            },
            {
                "id": "python_accessibility",
                "title": "Accessibility",
                "ok": False,
                "detail": "Needs approval.",
                "settings_pane": "accessibility",
                "can_prompt": True,
                "prompt_target": "accessibility",
            },
            {
                "id": "python_input_monitoring",
                "title": "Input Monitoring (Double-Escape Hard Stop)",
                "ok": False,
                "detail": "Needs approval for global double-Escape.",
                "settings_pane": "input_monitoring",
                "can_prompt": True,
                "prompt_target": "input_monitoring",
            },
            {
                "id": "python_automation",
                "title": "Automation (System Events)",
                "ok": True,
                "detail": "System Events reachable.",
                "settings_pane": "automation",
                "can_prompt": False,
            },
            {
                "id": "python_microphone",
                "title": "Microphone (Voice Input)",
                "ok": True,
                "detail": "Default input ready.",
                "settings_pane": "microphone",
                "can_prompt": False,
            },
        ],
    }
    direct = direct_permission_items(sample_report)
    assert [row["id"] for row in direct] == [
        "python_screen_recording",
        "python_accessibility",
        "python_input_monitoring",
        "python_automation",
        "python_microphone",
    ]
    assert direct[2]["prompt_target"] == "input_monitoring"
    assert direct[2]["settings_pane"] == "input_monitoring"
    assert "Privacy_ListenEvent" in PRIVACY_PANES[direct[2]["settings_pane"]]

    # Legacy user_facing_permission_items contract must remain intact for existing callers/tests
    legacy = user_facing_permission_items(sample_report)
    assert legacy[0]["id"] == "desktop_control"

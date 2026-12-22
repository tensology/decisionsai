"""Tests for TICKET: Base Jump Actuator - close the discrepancies found in the first real browser task.

Verifies Items 1-7 and Acceptance Criteria A-G offline (no external network, no AppleScript):
- A & B & 1: First-class `activate_browser_tab` instruction (URL or title substring + `expect_unique`
  + window raising + post-switch active tab title & URL read-back; refuses with candidates on >1 match;
  pinned by `tool_relevance.intent_tool_names`; zero `osascript`/AppleScript).
- C & 3: Forced wrong-foreground refusal returns `actual_foreground_app`, `expected_app`, and ONE
  `recommended_next_action` without auto-focusing.
- D & 4: Re-issue of the identical instruction after a changed precondition is allowed; identical repeat
  against identical state (after refusal or after success) is blocked.
- E & 2: Empty vision result triggers at most 2 retries (3 total attempts with backoff) and returns
  `status == "vision_unavailable"` with `failed_phase` (distinct from `refused_missing`), never success.
- F & 5 & 6: Tree-first targeting emits `targeting_source` + `resolution_reason`; read-only instructions
  return `observation` without invoking the verifier (`verification_ms == 0.0`); an `"unclear"` verifier
  result is never reported or counted as a pass anywhere (`BaseJumpActuator`, `BaseJumpRunRecorder`,
  `measure_diagnostic_runs`, `LiveDesktopRuntimeBridge._verify_step`).
- G & 7: Every step emits per-phase timings (`tree_collection_ms`, `model_call_ms`, `vision_grounder_ms`,
  `input_action_ms`, `verification_ms`, `total_ms`).
"""

from __future__ import annotations

import json
from pathlib import Path
import socket
import subprocess
from types import SimpleNamespace
from typing import Any

from PIL import Image, ImageDraw
import pytest

from distr.core.agent.services.live.actuator import BaseJumpActuator
from distr.core.agent.services.live.actuator_ipc import ActuatorRpcClient
from distr.core.agent.services.live.browser_tabs import Tab
from distr.core.agent.services.live.diagnostic_log import (
    BaseJumpRunRecorder,
    RunGoal,
    assemble_run_timeline,
    measure_diagnostic_runs,
    measure_retry_and_ambiguity_costs,
)
from distr.core.agent.services.live.live_control import WindowControl
from distr.core.agent.services.live.target_resolver import AXElement
from distr.core.agent.services.llm.tool_execution_policy import (
    remember_successful_tool_call,
    set_observed_precondition,
    tool_execution_block_reason,
)
from distr.core.agent.tool_relevance import intent_tool_names
from distr.core.agent.tools.input.base_jump_act import BaseJumpActTool
from distr.core.safety.acting_lease import desktop_acting_lease
from distr.gui.oracle.live_panel import LiveDisplayOption
from distr.gui.oracle.live_runtime import LiveDesktopRuntimeBridge


REQUIRED_PHASE_KEYS = {
    "tree_collection_ms",
    "model_call_ms",
    "vision_grounder_ms",
    "input_action_ms",
    "verification_ms",
    "total_ms",
}


@pytest.fixture(autouse=True)
def _block_network_and_applescript(monkeypatch: pytest.MonkeyPatch):
    """Forbid any external network socket or osascript/AppleScript invocation."""
    desktop_acting_lease.force_release(reason="test_setup")
    orig_run = subprocess.run
    orig_popen = subprocess.Popen

    def _no_osascript_run(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        first = cmd[0] if isinstance(cmd, (list, tuple)) and cmd else str(cmd)
        if "osascript" in str(first).lower():
            raise AssertionError(f"AppleScript fallback is prohibited: {cmd!r}")
        return orig_run(cmd, *args, **kwargs)

    def _no_osascript_popen(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        first = cmd[0] if isinstance(cmd, (list, tuple)) and cmd else str(cmd)
        if "osascript" in str(first).lower():
            raise AssertionError(f"AppleScript fallback is prohibited: {cmd!r}")
        return orig_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _no_osascript_run)
    monkeypatch.setattr(subprocess, "Popen", _no_osascript_popen)
    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda addr, *a, **kw: (_ for _ in ()).throw(AssertionError(f"External network blocked: {addr!r}")),
    )
    yield
    desktop_acting_lease.force_release(reason="test_teardown")


def _display() -> LiveDisplayOption:
    return LiveDisplayOption(
        display_id="1",
        name="Built-in Retina",
        width=1440,
        height=900,
        x=0,
        y=0,
        scale_factor=2.0,
        is_primary=True,
    )


def _frame(tag: str = "A") -> Image.Image:
    img = Image.new("RGB", (640, 380), (24, 30, 48) if tag == "A" else (42, 58, 86))
    d = ImageDraw.Draw(img)
    d.rectangle((48, 48, 520, 220), fill=(235, 130, 40) if tag != "A" else (55, 115, 220))
    d.text((70, 90), f"Tag {tag}", fill=(255, 255, 255))
    return img


class _FakeBg:
    def __init__(self, *, target: tuple[int, int] = (4242, 101), owner: str = "Brave Browser", on_click: Any = None) -> None:
        self.bound_window: Any = target
        self._target = target
        self._owner = owner
        self._on_click = on_click
        self._ax = None
        self._attr = None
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


def _assert_timings(res: dict[str, Any]) -> dict[str, float]:
    phases = res["telemetry"]["phase_timings_ms"]
    assert REQUIRED_PHASE_KEYS.issubset(set(phases.keys()))
    for k in REQUIRED_PHASE_KEYS:
        assert isinstance(phases[k], (int, float)) and phases[k] >= 0.0
    assert res.get("resolution_reason"), f"Missing resolution_reason in {res}"
    return phases


def test_tool_relevance_pins_base_jump_act_for_browser_tab_open_requests() -> None:
    assert "base_jump_act" in intent_tool_names("open my Mailshot tab, third from left in Brave")
    assert "base_jump_act" in intent_tool_names("open my Guitar Tricks tab in Brave")
    assert "base_jump_act" in intent_tool_names("switch to the GitHub tab in Chrome")


@pytest.mark.asyncio
async def test_ac_a_b_c_d_g_activate_browser_tab_refusal_retry_and_duplicate_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercises AC A (<=3 calls), AC B (<=2 calls), AC C (wrong-foreground payload), AC D (precondition-keyed guard), and AC G."""
    monkeypatch.setattr(WindowControl, "windows", lambda self: iter([((4242, 101), "Brave Browser")]))
    monkeypatch.setattr(WindowControl, "signature", lambda self: None)
    monkeypatch.setattr(WindowControl, "safe", lambda self: True)

    fg = {"owner": "Antigravity", "title": "DecisionsAI - Antigravity"}
    raised_windows: list[tuple[int, int]] = []
    tabs = [
        {"title": "24/7 CEO MODE Live - YouTube - Pinned", "url": "https://www.youtube.com/watch?v=123", "point": (105, 50), "selected": False},
        {"title": "Inbox - Gmail - Pinned - Memory usage - 403 MB", "url": "https://mail.google.com/mail/u/0/#inbox", "point": (141, 50), "selected": True},
        {"title": "Mailshot - Pinned - Memory usage - 164 MB", "url": "https://mailshot.tensology.com/inbox", "point": (177, 50), "selected": False},
        {"title": "Guitar Tricks Online Guitar Lessons - Learn Guitar Today - Memory usage - 444 MB", "url": "https://www.guitartricks.com/home", "point": (405, 50), "selected": False},
        {"title": "Docs - Reference 1", "url": "https://docs.example.com/one", "point": (550, 50), "selected": False},
        {"title": "Docs - Reference 2", "url": "https://docs.example.com/two", "point": (690, 50), "selected": False},
    ]

    def _fake_read_tabs(_ctrl: Any, browser: str = "") -> list[Tab]:
        if browser and "brave" not in browser.lower():
            return []
        return [
            Tab(target=(4242, 101), title=t["title"], point=t["point"], selected=bool(t["selected"]), url=t["url"])
            for t in tabs
        ]

    def _fake_raise(_ctrl: Any, win_target: tuple[int, int]) -> bool:
        raised_windows.append(win_target)
        fg["owner"] = "Brave Browser"
        return True

    def _fake_activate(self_ctrl: WindowControl, name: str) -> dict[str, Any]:
        self_ctrl.target = (4242, 101)
        fg["owner"] = "Brave Browser" if "brave" in name.lower() else name
        sel = next((t for t in tabs if t["selected"]), tabs[0])
        fg["title"] = sel["title"]
        return {"ok": True, "activated": True, "pid": 4242, "window_id": 101}

    def _on_click(x: int, y: int, _action: str) -> None:
        for t in tabs:
            t["selected"] = (t["point"] == (x, y))
            if t["selected"]:
                fg["owner"] = "Brave Browser"
                fg["title"] = t["title"]

    monkeypatch.setattr("distr.core.agent.services.live.browser_tabs.read_tabs", _fake_read_tabs)
    monkeypatch.setattr("distr.core.agent.services.live.browser_tabs.raise_browser_window", _fake_raise)
    monkeypatch.setattr("distr.core.agent.services.live.actuator.raise_browser_window", _fake_raise)
    monkeypatch.setattr(WindowControl, "activate", _fake_activate)

    actuator = BaseJumpActuator(
        displays=(_display(),),
        background_input=_FakeBg(on_click=_on_click),
        ax_collector=lambda _d: [],
        frame_capturer=lambda: {"pil_image": _frame("B" if tabs[2]["selected"] else ("G" if tabs[3]["selected"] else "A"))},
        foreground_inspector=lambda: {
            "frontmost_owner": fg["owner"],
            "window_title": fg["title"],
            "pid": 4242,
            "modal_surface": "",
        },
        diagnostic_root_dir=tmp_path / "runs",
        auto_start_keyboard_monitor=False,
    )
    actuator.warm()
    tool = BaseJumpActTool(rpc_client=ActuatorRpcClient(inprocess_actuator=actuator))

    # --- RUN A: "open my Mailshot tab, third from left in Brave" (Antigravity frontmost) ---
    user_a = "open my Mailshot tab, third from left in Brave"
    owner_a = SimpleNamespace(
        _messages=[{"role": "user", "content": user_a}],
        _precondition_observer=lambda: (fg["owner"], fg["title"]),
    )
    goal_a = {
        "verb": "activate_browser_tab",
        "target": "Mailshot tab, third from left in Brave",
        "success_condition": "Mailshot tab is active in Brave Browser",
        "prohibited_actions": [],
    }
    step_mailshot = {
        "run_id": "run-mailshot-a",
        "goal": goal_a,
        "step": {
            "verb": "activate_browser_tab",
            "match": "Mailshot, third from left",
            "browser": "Brave",
            "expect_unique": True,
        },
    }

    # Call A1: Forced wrong-foreground refusal (AC C)
    assert tool_execution_block_reason(owner_a, "base_jump_act", step_mailshot, user_a) == ""
    raw_a1 = await tool._arun(**step_mailshot)
    remember_successful_tool_call(owner_a, "base_jump_act", step_mailshot, user_a, raw_a1)
    r_a1 = json.loads(raw_a1)
    _assert_timings(r_a1)
    assert r_a1["ok"] is False
    assert r_a1["status"] == "refused_disagreement"
    assert r_a1["actual_foreground_app"] == "Antigravity"
    assert r_a1["expected_app"] == "Brave Browser"
    assert isinstance(r_a1["recommended_next_action"], dict)
    assert r_a1["recommended_next_action"]["arguments"]["step"]["verb"] == "focus_window"
    assert r_a1["recommended_next_action"]["arguments"]["step"]["target_query"] == "Brave Browser"

    # AC D check 1: Blindly repeating the identical refused instruction while precondition is STILL Antigravity is BLOCKED!
    blind_repeat_block = tool_execution_block_reason(owner_a, "base_jump_act", step_mailshot, user_a)
    assert "unchanged precondition" in blind_repeat_block
    assert "Legal next action:" in blind_repeat_block

    # Call A2: Execute recommended_next_action (focus_window Brave Browser)
    step_focus = dict(r_a1["recommended_next_action"]["arguments"])
    assert tool_execution_block_reason(owner_a, "base_jump_act", step_focus, user_a) == ""
    raw_a2 = await tool._arun(**step_focus)
    remember_successful_tool_call(owner_a, "base_jump_act", step_focus, user_a, raw_a2)
    r_a2 = json.loads(raw_a2)
    _assert_timings(r_a2)
    assert r_a2["ok"] is True
    assert fg["owner"] == "Brave Browser"

    # Call A3: Re-issue the EXACT SAME step_mailshot instruction now that precondition changed to Brave Browser (AC D -> ALLOWED!)
    assert tool_execution_block_reason(owner_a, "base_jump_act", step_mailshot, user_a) == ""
    raw_a3 = await tool._arun(**step_mailshot)
    remember_successful_tool_call(owner_a, "base_jump_act", step_mailshot, user_a, raw_a3)
    r_a3 = json.loads(raw_a3)
    _assert_timings(r_a3)
    assert r_a3["ok"] is True
    assert r_a3["passed"] is True
    assert r_a3["status"] == "acted_verified"
    assert r_a3["matched_count"] == 1
    assert r_a3["matched_title"] == "Mailshot"
    assert r_a3["matched_url"] == "https://mailshot.tensology.com/inbox"
    assert r_a3["active_tab_readback"]["selected"] is True
    assert r_a3["active_tab_readback"]["url"] == "https://mailshot.tensology.com/inbox"
    assert (4242, 101) in raised_windows

    # AC D check 2: Repeating the identical succeeded instruction against IDENTICAL state (Mailshot still active in Brave) is BLOCKED!
    dup_same_state = tool_execution_block_reason(owner_a, "base_jump_act", step_mailshot, user_a)
    assert "Blocked duplicate mutation" in dup_same_state

    # --- RUN B: "open my Guitar Tricks tab in Brave" (AC B: <= 2 calls, URL or title substring) ---
    user_b = "open my Guitar Tricks tab in Brave"
    owner_b = SimpleNamespace(
        _messages=[{"role": "user", "content": user_b}],
        _precondition_observer=lambda: (fg["owner"], fg["title"]),
    )
    step_guitar = {
        "run_id": "run-guitar-b",
        "goal": {
            "verb": "activate_browser_tab",
            "target": "Guitar Tricks tab in Brave",
            "success_condition": "Guitar Tricks tab is active in Brave Browser",
            "prohibited_actions": [],
        },
        "step": {
            "verb": "activate_browser_tab",
            "match": "guitartricks.com",
            "browser": "Brave Browser",
            "expect_unique": True,
        },
    }
    assert tool_execution_block_reason(owner_b, "base_jump_act", step_guitar, user_b) == ""
    raw_b1 = await tool._arun(**step_guitar)
    remember_successful_tool_call(owner_b, "base_jump_act", step_guitar, user_b, raw_b1)
    r_b1 = json.loads(raw_b1)
    _assert_timings(r_b1)
    assert r_b1["ok"] is True
    assert r_b1["status"] == "acted_verified"
    assert r_b1["matched_count"] == 1
    assert "Guitar Tricks" in r_b1["matched_title"]
    assert r_b1["matched_url"] == "https://www.guitartricks.com/home"
    assert r_b1["active_tab_readback"]["selected"] is True

    # Item 1 ambiguity check: >1 matching tabs ("docs.example.com") refuses with candidates[] and matched_count=2 without choosing!
    raw_ambig = await tool._arun(
        run_id="run-docs-ambig",
        goal={"verb": "activate_browser_tab", "target": "Docs tab", "success_condition": "Docs active"},
        step={"verb": "activate_browser_tab", "match": "docs.example.com", "browser": "Brave Browser", "expect_unique": True},
    )
    r_ambig = json.loads(raw_ambig)
    _assert_timings(r_ambig)
    assert r_ambig["ok"] is False
    assert r_ambig["status"] == "refused_ambiguous"
    assert r_ambig["matched_count"] == 2
    assert len(r_ambig["candidates"]) == 2
    # Guitar Tricks remains selected (did not choose!)
    assert tabs[3]["selected"] is True


@pytest.mark.asyncio
async def test_ac_e_and_f_vision_unavailable_readonly_no_verifier_and_unclear_never_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercises AC E (max 2 retries -> vision_unavailable + failed_phase) and AC F (read-only skips verifier; unclear never pass)."""
    monkeypatch.setattr(WindowControl, "windows", lambda self: iter([((4242, 101), "Brave Browser")]))
    monkeypatch.setattr(WindowControl, "signature", lambda self: None)
    monkeypatch.setattr(WindowControl, "safe", lambda self: True)

    # 1) AC E: Empty vision retries twice (3 attempts total) and returns status="vision_unavailable" with failed_phase
    calls = {"n": 0}

    def _always_empty(_img: Any, _p: str) -> str:
        calls["n"] += 1
        return ""

    act_empty = BaseJumpActuator(
        displays=(_display(),),
        background_input=_FakeBg(),
        ax_collector=lambda _d: [],
        vision_caller=_always_empty,
        frame_capturer=lambda: {"pil_image": _frame()},
        foreground_inspector=lambda: {"frontmost_owner": "Brave Browser", "window_title": "App", "pid": 4242, "modal_surface": ""},
        diagnostic_root_dir=tmp_path / "runs_e",
        auto_start_keyboard_monitor=False,
    )
    act_empty.warm()
    res_e = await act_empty.act(
        run_id="run-e",
        goal={"verb": "click", "target": "Unlabeled Icon", "success_condition": "Opened"},
        step={"verb": "click", "target_query": "Unlabeled Icon"},
    )
    _assert_timings(res_e)
    assert calls["n"] == 3  # 1 initial + 2 retries
    assert res_e["ok"] is False
    assert res_e["passed"] is False
    assert res_e["status"] == "vision_unavailable"
    assert res_e["failed_phase"] == "vision_grounder"
    assert res_e["status"] != "refused_missing"  # Distinct from "nothing matched"

    # 2) AC F part 1: Read-only observation returns `observation` without invoking verifier
    verifier_invocations = {"n": 0}

    def _unclear_verifier(*_a: Any, **_k: Any) -> str:
        verifier_invocations["n"] += 1
        return '{"goal_verified": "unclear", "detail": "Cannot tell if modal submitted"}'

    state_tag = {"v": "A"}
    act_f = BaseJumpActuator(
        displays=(_display(),),
        background_input=_FakeBg(on_click=lambda *_: state_tag.__setitem__("v", "B")),
        ax_collector=lambda _d: [
            AXElement(
                role="AXButton",
                label="Submit Order",
                x=260,
                y=180,
                width=120,
                height=34,
                display_id="1",
                owner="Brave Browser",
                is_frontmost=True,
                tree_path='Brave Browser > AXButton "Submit Order"',
            )
        ],
        verifier_caller=_unclear_verifier,
        frame_capturer=lambda: {"pil_image": _frame(state_tag["v"])},
        foreground_inspector=lambda: {"frontmost_owner": "Brave Browser", "window_title": "Checkout", "pid": 4242, "modal_surface": ""},
        diagnostic_root_dir=tmp_path / "runs_f",
        auto_start_keyboard_monitor=False,
    )
    act_f.warm()

    res_obs = await act_f.act(
        run_id="run-f",
        goal={"verb": "click", "target": "Submit Order", "success_condition": "Order submitted"},
        step={"verb": "check", "text": "Is the Submit Order button visible?"},
    )
    t_obs = _assert_timings(res_obs)
    assert res_obs["ok"] is True
    assert res_obs["targeting_source"] == "tree"
    assert res_obs["observation"]["verifier_invoked"] is False
    assert verifier_invocations["n"] == 0
    assert t_obs["verification_ms"] == 0.0

    # 3) AC F part 2: Mutating step whose verifier returns "unclear" is NEVER reported or counted as a pass anywhere!
    res_mut_unclear = await act_f.act(
        run_id="run-f",
        goal={"verb": "click", "target": "Submit Order", "success_condition": "Order submitted"},
        step={"verb": "click", "target_query": "Submit Order"},
    )
    _assert_timings(res_mut_unclear)
    assert verifier_invocations["n"] == 1
    assert res_mut_unclear["ok"] is False
    assert res_mut_unclear["passed"] is False
    assert res_mut_unclear["status"] == "unverified"
    assert res_mut_unclear["post_state"]["goal_verified"] == "unverified"

    rdir = tmp_path / "runs_f" / "runs" / "run-f"
    assembled = assemble_run_timeline(rdir, embed_frames=False)
    # Step 2 (unclear verifier) must NOT be counted in outcomes["success"]!
    assert assembled["timeline"][1]["action_log"]["outcome"]["status"] == "error"
    assert assembled["timeline"][1]["action_log"]["outcome"]["ok"] is False
    metrics = measure_diagnostic_runs([rdir])
    assert metrics["successful_tasks"] == 0
    retry_metrics = measure_retry_and_ambiguity_costs([rdir])
    assert retry_metrics["failed_steps"] >= 1

    # Also verify LiveDesktopRuntimeBridge._run_post_action_verifier never lets {"goal_verified": "unclear"} fall back to det_verified=True!
    bridge = LiveDesktopRuntimeBridge(
        verifier_caller=lambda _p, max_tokens=80: '{"goal_verified": "unclear", "detail": "Ambiguous post state"}',
    )
    v_live = await bridge._run_post_action_verifier(
        goal=RunGoal(verb="click", target="Submit Order", success_condition="Submitted"),
        tool_name="click",
        args={"target": "Submit Order"},
        res={"ok": True},
        prov={"chosen_target_name": "Submit Order", "chosen_target_role": "AXButton"},
        visual_changed=True,
        state_changed=True,
    )
    assert v_live["goal_verified"] is False

    # And verify _run_post_action_verifier never invokes verifier_caller on read-only 'check'!
    readonly_verifier_calls = {"n": 0}
    bridge_ro = LiveDesktopRuntimeBridge(
        verifier_caller=lambda _p, max_tokens=80: (readonly_verifier_calls.__setitem__("n", readonly_verifier_calls["n"] + 1) or '{"goal_verified": true}'),
    )
    v_ro = await bridge_ro._run_post_action_verifier(
        goal=RunGoal(verb="check", target="Submit Order", success_condition="Observed"),
        tool_name="check",
        args={"question": "Is Submit Order visible?"},
        res={"ok": True, "answer": "yes"},
        prov={"chosen_target_name": "Submit Order", "chosen_target_role": "AXButton"},
        visual_changed=False,
        state_changed=True,
    )
    assert readonly_verifier_calls["n"] == 0
    assert v_ro["goal_verified"] is True

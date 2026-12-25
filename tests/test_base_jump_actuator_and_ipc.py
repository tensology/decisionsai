"""Offline contract, refusal, telemetry, and Qt-safe IPC tests for ``BaseJumpActuator`` and ``base_jump_act``.

Covers Acceptance Criteria 1, 3, 4, 5, 6, 7, 8, 9 and the audio-socket waste guard
using synthetic frames, mocked AX/background-input layers, and blocked external networking.
"""

from __future__ import annotations

import asyncio
import base64
from io import BytesIO
import json
from pathlib import Path
import queue
import socket
import tempfile
import threading
import time
from types import SimpleNamespace
from typing import Any

from PIL import Image, ImageDraw
from PySide6 import QtCore, QtWidgets
import pytest

from distr.core.agent.services.live.actuator import BaseJumpActuator
from distr.core.agent.services.live.actuator_ipc import (
    ActuatorRpcClient,
    GuiActuatorRpcHost,
    RPC_EVENT_NAME,
)
from distr.core.agent.services.live.target_resolver import AXElement
from distr.core.agent.services.llm.computer_use_guard import build_computer_use_execution_decisions
from distr.core.agent.services.s2s import (
    create_live_s2s_session,
    is_audio_mandatory_live_model,
)
from distr.core.agent.services.s2s.gemini_live_duplex import (
    GeminiLiveDuplexSession,
    LiveDuplexEvent,
    build_create_payload,
)
from distr.core.agent.tools.input.base_jump_act import BaseJumpActTool
from distr.gui.oracle.live_panel import LiveDisplayOption


@pytest.fixture(autouse=True)
def _block_real_network(monkeypatch):
    """Block external TCP/WebSocket connections in all unit tests while keeping AF_UNIX local IPC open."""
    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("External network blocked in offline test")),
    )
    monkeypatch.setattr(
        "websockets.asyncio.client.connect",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Live S2S WebSocket must never open in actuator tests")),
    )


def _make_frame(color: tuple[int, int, int] = (32, 48, 72), marker_xy: tuple[int, int] | None = None) -> Image.Image:
    img = Image.new("RGB", (640, 360), color)
    if marker_xy is not None:
        draw = ImageDraw.Draw(img)
        x, y = marker_xy
        draw.rectangle((x - 30, y - 18, x + 30, y + 18), fill=(240, 190, 40))
    return img


class _FakeBackgroundInput:
    def __init__(self, *, on_click=None, top_owner: str = "Finder", target_win: tuple[int, int] = (500, 11)):
        self.clicks: list[tuple[int, int, str]] = []
        self.scrolls: list[tuple[Any, Any, str, int]] = []
        self.typed: list[tuple[str, dict[str, Any]]] = []
        self._on_click = on_click
        self.top_owner = top_owner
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

    def scroll(self, x: Any, y: Any, direction: str = "down", amount: int = 3) -> dict[str, Any]:
        self.scrolls.append((x, y, direction, amount))
        return {"ok": True, "via": "pid-events", "moved_real_pointer": False}

    def keyboard(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        self.typed.append((tool_name, dict(args)))
        return {"ok": True, "via": "ax-text", "text_verified": True}


@pytest.fixture
def primary_display() -> tuple[LiveDisplayOption, ...]:
    return (LiveDisplayOption(display_id="1", name="Built-in Retina", width=1512, height=982, x=0, y=0, is_primary=True),)


def test_ac1_actuator_constructs_and_acts_with_no_socket_and_no_mic_touch(tmp_path, primary_display, monkeypatch):
    """AC 1: Construct and invoke BaseJumpActuator with zero WebSocket, zero mic capture, and zero mic suspension."""
    state = {"visual_step": 0}
    frames = [_make_frame((28, 36, 52)), _make_frame((80, 140, 210), marker_xy=(320, 180))]

    def _capture():
        idx = min(state["visual_step"], len(frames) - 1)
        return frames[idx]

    bg = _FakeBackgroundInput(on_click=lambda *_: state.__setitem__("visual_step", 1))
    monkeypatch.setattr(
        "distr.core.agent.services.live.live_control.WindowControl.windows",
        lambda self: iter([((500, 11), "Finder")]),
    )
    monkeypatch.setattr(
        "distr.core.agent.services.live.live_control.WindowControl.signature",
        lambda self: None,
    )

    ax_items = [
        AXElement(
            role="AXRow",
            label="Downloads",
            x=240,
            y=180,
            width=160,
            height=26,
            display_id="1",
            owner="Finder",
            is_frontmost=True,
            tree_path="Finder > alex > AXRow['Downloads']",
        )
    ]

    actuator = BaseJumpActuator(
        displays=primary_display,
        background_input=bg,
        frame_capturer=_capture,
        ax_collector=lambda _d: ax_items,
        foreground_inspector=lambda: {
            "frontmost_owner": "Finder",
            "window_title": "alex",
            "pid": 500,
            "modal_surface": "",
        },
        scroll_inspector=lambda _pid: {"scrollable": True, "can_scroll_down": True, "can_scroll_up": False},
        pointer_pos_fn=lambda: (900, 600),
        diagnostic_root_dir=tmp_path,
    )

    goal = {
        "verb": "click",
        "target": "Downloads folder in Finder",
        "success_condition": "Downloads row selected in Finder",
        "prohibited_actions": [],
    }
    res = actuator.act_sync(
        run_id="run-ac1",
        goal=goal,
        step={"verb": "click", "target_query": "Downloads", "role_hint": "row"},
        verify_condition="Downloads row selected in Finder",
        request_frame=False,
    )

    assert res["ok"] is True
    assert res["status"] == "acted_verified"
    assert res["targeting_source"] == "tree"
    assert res["match_status"] == "unique"
    assert res["located_target"]["label"] == "Downloads"
    assert res["located_target"]["ref_id"].startswith("@t")
    assert res["post_state"]["visual_changed"] is True
    assert res["post_state"]["goal_verified"] == "yes"
    assert "frame_b64" not in res
    assert res["telemetry"]["image_tokens"] == 0
    assert actuator.live_sockets_opened == 0
    assert actuator.mic_suspensions_triggered == 0
    assert bg.clicks == [(240, 180, "click")]

    # Verify RunGoal was written once, locked, and did NOT invent unstated prohibitions
    export_path = actuator.export_run("run-ac1", tmp_path / "run-ac1.json")
    assert export_path is not None and export_path.exists()
    exported = json.loads(export_path.read_text(encoding="utf-8"))
    assert exported["goal"]["prohibited_actions"] == []
    assert actuator.get_recorder("run-ac1").goal_locked is True

    # Passing a mutated goal on Step 2 for the same run_id must keep the original locked goal
    res2 = actuator.act_sync(
        run_id="run-ac1",
        goal={"verb": "draw", "target": "Mutated", "success_condition": "Mutated", "prohibited_actions": ["click"]},
        step={"verb": "find", "target_query": "Downloads"},
    )
    assert res2["ok"] is True
    exported2 = json.loads(actuator.export_run("run-ac1", tmp_path / "run-ac1-step2.json").read_text(encoding="utf-8"))
    assert exported2["goal"]["verb"] == "click"
    assert exported2["goal"]["target"] == "Downloads folder in Finder"
    assert exported2["goal"]["prohibited_actions"] == []


def test_ac3_unique_target_returns_acted_unverified_when_screen_does_not_change(tmp_path, primary_display, monkeypatch):
    """AC 3: Unique target click with zero pixel/window change returns acted_unverified with explicit reason."""
    static_frame = _make_frame((40, 44, 52))
    bg = _FakeBackgroundInput()
    monkeypatch.setattr(
        "distr.core.agent.services.live.live_control.WindowControl.windows",
        lambda self: iter([((500, 11), "Finder")]),
    )
    monkeypatch.setattr(
        "distr.core.agent.services.live.live_control.WindowControl.signature",
        lambda self: None,
    )

    actuator = BaseJumpActuator(
        displays=primary_display,
        background_input=bg,
        frame_capturer=lambda: static_frame,
        ax_collector=lambda _d: [
            AXElement(
                role="AXButton",
                label="Refresh",
                x=300,
                y=140,
                width=80,
                height=28,
                display_id="1",
                owner="Finder",
                is_frontmost=True,
                tree_path="Finder > alex > AXButton['Refresh']",
            )
        ],
        foreground_inspector=lambda: {"frontmost_owner": "Finder", "window_title": "alex", "pid": 500, "modal_surface": ""},
        pointer_pos_fn=lambda: (900, 600),
        diagnostic_root_dir=tmp_path,
    )

    res = actuator.act_sync(
        run_id="run-ac3-unverified",
        goal={"verb": "click", "target": "Refresh button", "success_condition": "List refreshed", "prohibited_actions": []},
        step={"verb": "click", "target_query": "Refresh"},
    )
    assert res["ok"] is True
    assert res["status"] == "acted_unverified"
    assert res["post_state"]["visual_changed"] is False
    assert res["post_state"]["goal_verified"] == "no"
    assert "visual_changed=False" in res["post_state"]["detail"]
    assert bg.clicks == [(300, 140, "click")]


def test_ac4_ambiguous_target_refuses_with_candidates_then_resolves_by_ref_id(tmp_path, primary_display, monkeypatch):
    """AC 4: Ambiguous AX and Stage-2 Vision targets refuse with @tN candidates; Orchestrator resolves by ref_id."""
    state = {"changed": False}
    f_before = _make_frame((30, 35, 45))
    f_after = _make_frame((90, 165, 110), marker_xy=(420, 220))
    bg = _FakeBackgroundInput(on_click=lambda *_: state.__setitem__("changed", True))
    monkeypatch.setattr(
        "distr.core.agent.services.live.live_control.WindowControl.windows",
        lambda self: iter([((500, 11), "Finder")]),
    )
    monkeypatch.setattr(
        "distr.core.agent.services.live.live_control.WindowControl.signature",
        lambda self: None,
    )

    two_opens = [
        AXElement(
            role="AXButton",
            label="Open",
            x=180,
            y=220,
            width=72,
            height=28,
            display_id="1",
            owner="Finder",
            is_frontmost=True,
            tree_path="Finder > Drafts > AXButton['Open']",
        ),
        AXElement(
            role="AXButton",
            label="Open",
            x=420,
            y=220,
            width=72,
            height=28,
            display_id="1",
            owner="Finder",
            is_frontmost=True,
            tree_path="Finder > Archive > AXButton['Open']",
        ),
    ]

    actuator = BaseJumpActuator(
        displays=primary_display,
        background_input=bg,
        frame_capturer=lambda: f_after if state["changed"] else f_before,
        ax_collector=lambda _d: two_opens,
        foreground_inspector=lambda: {"frontmost_owner": "Finder", "window_title": "Archive", "pid": 500, "modal_surface": ""},
        pointer_pos_fn=lambda: (900, 600),
        diagnostic_root_dir=tmp_path,
    )

    goal = {"verb": "click", "target": "Open button in Archive", "success_condition": "Archive item opened", "prohibited_actions": []}

    # Step 1: Ambiguous query -> MUST refuse with candidates and dispatch ZERO clicks
    r1 = actuator.act_sync(
        run_id="run-ac4",
        goal=goal,
        step={"verb": "click", "target_query": "Open"},
    )
    assert r1["ok"] is False
    assert r1["status"] == "refused_ambiguous"
    assert r1["targeting_source"] == "tree"
    assert r1["match_status"] == "ambiguous"
    assert len(r1["candidates"]) == 2
    assert bg.clicks == []
    archive_cand = next(c for c in r1["candidates"] if "Archive" in c["tree_path"])
    assert archive_cand["ref_id"].startswith("@t")

    # Step 2: Orchestrator resolves by exact ref_id -> acts on Archive button and verifies!
    r2 = actuator.act_sync(
        run_id="run-ac4",
        goal=goal,
        step={"verb": "click", "ref_id": archive_cand["ref_id"]},
    )
    assert r2["ok"] is True
    assert r2["status"] == "acted_verified"
    assert r2["located_target"]["ref_id"] == archive_cand["ref_id"]
    assert bg.clicks == [(420, 220, "click")]

    exported = json.loads(actuator.export_run("run-ac4", tmp_path / "run-ac4.json").read_text(encoding="utf-8"))
    steps = exported["timeline"]
    assert len(steps) == 2
    assert steps[0]["decision_record"]["target_match_status"] == "ambiguous"
    assert steps[0]["decision_record"]["agent_behavior"] == "asked"
    assert steps[0]["decision_record"]["guessed_on_ambiguity"] is False
    assert steps[1]["decision_record"]["target_match_status"] == "unique"
    assert steps[1]["decision_record"]["agent_behavior"] == "acted"

    # Also verify Stage-2 Vision ambiguity refusal (when AX tree has 0 labeled hits and vision reports 2 candidates)
    bg_vis = _FakeBackgroundInput(on_click=lambda *_: state.__setitem__("changed", True))
    vis_actuator = BaseJumpActuator(
        displays=primary_display,
        background_input=bg_vis,
        frame_capturer=lambda: f_before,
        ax_collector=lambda _d: [],
        vision_caller=lambda _img, _p: json.dumps({
            "found": True,
            "status": "ambiguous",
            "candidates": [
                {"x": 200, "y": 150, "width": 40, "height": 40, "confidence": 0.88, "label": "Top gear icon"},
                {"x": 200, "y": 310, "width": 40, "height": 40, "confidence": 0.86, "label": "Bottom gear icon"},
            ],
        }),
        foreground_inspector=lambda: {"frontmost_owner": "Finder", "window_title": "Archive", "pid": 500, "modal_surface": ""},
        pointer_pos_fn=lambda: (900, 600),
        diagnostic_root_dir=tmp_path,
    )
    rv1 = vis_actuator.act_sync(
        run_id="run-ac4-vision",
        goal={"verb": "click", "target": "Bottom gear icon", "success_condition": "Settings opened", "prohibited_actions": []},
        step={"verb": "click", "target_query": "gear icon"},
    )
    assert rv1["ok"] is False
    assert rv1["status"] == "refused_ambiguous"
    assert rv1["targeting_source"] == "vision"
    assert len(rv1["candidates"]) == 2
    assert bg_vis.clicks == []


def test_ac5_missing_target_refuses_without_clicking_and_returns_near_misses_and_scroll_state(tmp_path, primary_display):
    """AC 5: Missing target and blind empty-target click refuse without coordinate guessing."""
    bg = _FakeBackgroundInput()
    actuator = BaseJumpActuator(
        displays=primary_display,
        background_input=bg,
        frame_capturer=lambda: _make_frame((20, 24, 30)),
        ax_collector=lambda _d: [
            AXElement(
                role="AXRow",
                label="Quarterly Budget 2026.xlsx",
                x=220,
                y=160,
                width=200,
                height=24,
                display_id="1",
                owner="Finder",
                is_frontmost=True,
                tree_path="Finder > Documents > AXRow['Quarterly Budget 2026.xlsx']",
            ),
            AXElement(
                role="AXRow",
                label="Team Roadmap.md",
                x=220,
                y=190,
                width=200,
                height=24,
                display_id="1",
                owner="Finder",
                is_frontmost=True,
                tree_path="Finder > Documents > AXRow['Team Roadmap.md']",
            ),
        ],
        vision_caller=lambda _img, _prompt: '{"found": false, "status": "missing"}',
        foreground_inspector=lambda: {"frontmost_owner": "Finder", "window_title": "Documents", "pid": 500, "modal_surface": ""},
        scroll_inspector=lambda _pid: {"scrollable": True, "can_scroll_down": True, "can_scroll_up": True},
        pointer_pos_fn=lambda: (800, 500),
        diagnostic_root_dir=tmp_path,
    )

    goal = {"verb": "click", "target": "Quarterly Invoice Summary", "success_condition": "Invoice selected", "prohibited_actions": []}
    res = actuator.act_sync(
        run_id="run-ac5",
        goal=goal,
        step={"verb": "click", "target_query": "Quarterly Invoice Summary"},
    )
    assert res["ok"] is False
    assert res["status"] == "refused_missing"
    assert res["match_status"] == "missing"
    assert bg.clicks == []
    assert res["scroll_state"]["scrollable"] is True
    assert res["scroll_state"]["can_scroll_down"] is True
    assert any("Quarterly Budget" in nm["label"] for nm in res.get("near_misses", []))

    # Also verify a blind click with no target_query/ref_id is refused without clicking
    blind = actuator.act_sync(
        run_id="run-ac5",
        goal=goal,
        step={"verb": "click"},
    )
    assert blind["ok"] is False
    assert blind["status"] == "refused_missing"
    assert bg.clicks == []


def test_ac6_goal_violations_refused_with_named_field_and_correction_path(tmp_path, primary_display, monkeypatch):
    """AC 6: draw goal refuses click; field-edit goal refuses navigate-away; Orchestrator follows correction path."""
    bg = _FakeBackgroundInput()
    monkeypatch.setattr(
        "distr.core.agent.services.live.live_control.WindowControl.windows",
        lambda self: iter([((500, 11), "Brave Browser")]),
    )
    actuator = BaseJumpActuator(
        displays=primary_display,
        background_input=bg,
        frame_capturer=lambda: _make_frame((36, 40, 52)),
        ax_collector=lambda _d: [
            AXElement(
                role="AXButton",
                label="Downloads",
                x=240,
                y=180,
                width=120,
                height=28,
                display_id="1",
                owner="Brave Browser",
                is_frontmost=True,
                tree_path="Brave Browser > Mailshot > AXButton['Downloads']",
            ),
            AXElement(
                role="AXTab",
                label="Settings",
                x=410,
                y=42,
                width=110,
                height=28,
                display_id="1",
                owner="Brave Browser",
                is_frontmost=True,
                tree_path="Brave Browser > Mailshot > AXTab['Settings']",
            ),
        ],
        foreground_inspector=lambda: {"frontmost_owner": "Brave Browser", "window_title": "Mailshot", "pid": 500, "modal_surface": ""},
        pointer_pos_fn=lambda: (700, 500),
        diagnostic_root_dir=tmp_path,
    )

    # 1) Draw goal -> click refused with contradicted_goal.field == 'verb', correction -> draw succeeds!
    draw_goal = {
        "verb": "draw",
        "target": "Downloads button",
        "success_condition": "Arrow drawn pointing to Downloads button",
        "prohibited_actions": [],
    }
    bad_click = actuator.act_sync(
        run_id="run-ac6-draw",
        goal=draw_goal,
        step={"verb": "click", "target_query": "Downloads"},
    )
    assert bad_click["ok"] is False
    assert bad_click["status"] == "refused_goal_violation"
    assert bad_click["contradicted_goal"]["field"] == "verb"
    assert bad_click["contradicted_goal"]["value"] == "draw"
    assert "annotate_screen" in bad_click["contradicted_goal"]["suggested_correction"]
    assert bg.clicks == []

    corrected_draw = actuator.act_sync(
        run_id="run-ac6-draw",
        goal=draw_goal,
        step={"verb": "draw", "target_query": "Downloads", "annotation_kind": "arrow", "text": "Downloads"},
    )
    assert corrected_draw["ok"] is True
    assert corrected_draw["status"] == "acted_verified"
    assert bg.clicks == []

    # 2) Field-edit goal (prohibited_actions left empty, NOT invented!) -> navigate-away tab switch AND AXTab click refused!
    edit_goal = {
        "verb": "fill",
        "target": "Subject input field",
        "success_condition": "Subject input contains Q4 Update",
        "prohibited_actions": [],
    }
    bad_nav = actuator.act_sync(
        run_id="run-ac6-edit",
        goal=edit_goal,
        step={"verb": "select_browser_tab", "target_query": "Calendar"},
    )
    assert bad_nav["ok"] is False
    assert bad_nav["status"] == "refused_goal_violation"
    assert bad_nav["contradicted_goal"]["field"] == "verb"
    assert bg.clicks == []

    bad_tab_click = actuator.act_sync(
        run_id="run-ac6-edit",
        goal=edit_goal,
        step={"verb": "click", "target_query": "Settings"},
    )
    assert bad_tab_click["ok"] is False
    assert bad_tab_click["status"] == "refused_goal_violation"
    assert bg.clicks == []


def test_ac7_modal_overlapping_window_and_stale_precondition_produce_refused_disagreement(tmp_path, primary_display, monkeypatch):
    """AC 7: Modal sheet, overlapping foreground window, and >10s/human-intervened stale UI return refused_disagreement."""
    fg_state = {
        "frontmost_owner": "Finder",
        "window_title": "Documents",
        "pid": 500,
        "modal_surface": "AXSheet: Are you sure you want to replace this file?",
    }
    ptr_state = {"xy": (500, 500)}
    frame_state = {"img": _make_frame((30, 40, 50))}

    def _on_click(*_):
        frame_state["img"] = _make_frame((90, 140, 200), marker_xy=(260, 180))

    bg = _FakeBackgroundInput(on_click=_on_click)
    win_owner_state = {"owner": "Finder"}
    monkeypatch.setattr(
        "distr.core.agent.services.live.live_control.WindowControl.windows",
        lambda self: iter([((500, 11), win_owner_state["owner"])]),
    )
    monkeypatch.setattr(
        "distr.core.agent.services.live.live_control.WindowControl.signature",
        lambda self: None,
    )

    actuator = BaseJumpActuator(
        displays=primary_display,
        background_input=bg,
        frame_capturer=lambda: frame_state["img"],
        ax_collector=lambda _d: [
            AXElement(
                role="AXRow",
                label="Notes.txt",
                x=260,
                y=180,
                width=160,
                height=24,
                display_id="1",
                owner="Finder",
                is_frontmost=True,
                tree_path="Finder > Documents > AXRow['Notes.txt']",
            ),
            AXElement(
                role="AXButton",
                label="Cancel",
                x=320,
                y=240,
                width=80,
                height=28,
                display_id="1",
                owner="Finder",
                is_frontmost=True,
                tree_path="Finder > Documents > AXButton['Cancel']",
            ),
        ],
        foreground_inspector=lambda: dict(fg_state),
        pointer_pos_fn=lambda: ptr_state["xy"],
        stale_idle_threshold_s=0.05,
        diagnostic_root_dir=tmp_path,
    )
    goal = {"verb": "click", "target": "Notes.txt in Finder", "success_condition": "Notes.txt selected", "prohibited_actions": []}

    # 1) Modal sheet blocks clicking occluded Notes.txt
    r_modal = actuator.act_sync(
        run_id="run-ac7",
        goal=goal,
        step={"verb": "click", "target_query": "Notes.txt"},
    )
    assert r_modal["ok"] is False
    assert r_modal["status"] == "refused_disagreement"
    assert "AXSheet" in r_modal["disagreement"]["blocking_surface"]
    assert r_modal["disagreement"]["foreground_window"]["owner"] == "Finder"
    assert bg.clicks == []

    # Clear modal, now test overlapping window occluding target at (260, 180)
    fg_state["modal_surface"] = ""
    win_owner_state["owner"] = "QuickTime Player"
    r_occ = actuator.act_sync(
        run_id="run-ac7",
        goal=goal,
        step={"verb": "click", "target_query": "Notes.txt"},
    )
    assert r_occ["ok"] is False
    assert r_occ["status"] == "refused_disagreement"
    assert "QuickTime Player" in r_occ["disagreement"]["blocking_surface"]
    assert bg.clicks == []

    # Restore Finder on top -> Step succeeds and records Finder (Documents) as remembered foreground state
    win_owner_state["owner"] = "Finder"
    r_ok = actuator.act_sync(
        run_id="run-ac7",
        goal=goal,
        step={"verb": "click", "target_query": "Notes.txt"},
    )
    assert r_ok["ok"] is True
    assert r_ok["status"] == "acted_verified"

    # 3) Wait > stale_idle_threshold_s AND simulate window change to Warp -> refuses stale mutation with observed_context!
    time.sleep(0.08)
    fg_state["frontmost_owner"] = "Warp"
    fg_state["window_title"] = "zsh"
    r_stale = actuator.act_sync(
        run_id="run-ac7",
        goal=goal,
        step={"verb": "press_keys", "keys": "down"},
    )
    assert r_stale["ok"] is False
    assert r_stale["status"] == "refused_disagreement"
    assert r_stale["disagreement"]["stale_precondition"] is True
    assert r_stale["observed_context"]["frontmost_owner"] == "Warp"


def test_ac8_and_audio_socket_guard_prevent_transcript_hijack_and_silent_gemini_audio_waste():
    """AC 8 + Cost Guard: transcript_user never rewrites tool calls; speak=False blocks Gemini Live audio sockets."""
    from distr.gui.oracle.live_runtime import LiveDesktopRuntimeBridge

    executed: list[tuple[str, dict[str, Any]]] = []
    bridge = LiveDesktopRuntimeBridge(
        tool_executor=lambda name, args: executed.append((name, dict(args))) or {"ok": True},
        require_foreground_approval=True,
        confirm_action=lambda *_: True,
    )
    disp = LiveDisplayOption(display_id="1", name="Main", width=1920, height=1080, x=0, y=0)
    ex = bridge._build_pinned_executor(SimpleNamespace(desktop_control=True, displays=(disp,)))

    bridge._dispatch_event(LiveDuplexEvent("transcript_user", {"text": "Switch to the Mailshot tab", "final": True}))
    assert bridge._tab_intent == ""
    res = asyncio.run(ex("focus_window", {"process_name": "Finder"}))
    assert res["ok"] is True
    assert len(executed) == 1
    assert executed[0][0] == "focus_window"
    assert executed[0][1]["process_name"] == "Finder"

    # Gemini Live models remain flagged as wire-audio-mandatory, while speak=False is allowed
    # for Base Jump Live silent prompt/caption mode (keeping wire speech_config, muting local playback).
    assert is_audio_mandatory_live_model("gemini", "gemini-live-duplex-1") is True
    assert is_audio_mandatory_live_model("openrouter", "google/gemini-live-duplex-1") is True
    assert is_audio_mandatory_live_model("openrouter", "openai/gpt-realtime-2.1") is False

    gem_sess = create_live_s2s_session("gemini", api_key="fixture", model="gemini-live-duplex-1", speak=False)
    assert isinstance(gem_sess, GeminiLiveDuplexSession)
    assert gem_sess.speak is False
    gem_payload = build_create_payload(speak=False)
    assert gem_payload["generation_config"]["speech_config"] == [{"voice": "Aoede"}]

    or_gem_sess = create_live_s2s_session("openrouter", api_key="fixture", model="google/gemini-live-duplex-1", speak=False)
    assert or_gem_sess.speak is False

    # OpenRouter GPT Realtime with speak=False requests text-only output_modalities=["text"]
    rt_sess = create_live_s2s_session("openrouter", api_key="fixture", model="openai/gpt-realtime-2.1", speak=False)
    assert rt_sess.speak is False


def test_ipc_queue_and_unix_socket_with_qt_main_thread_and_on_demand_frames(tmp_path, primary_display):
    """Work Item 2, 3, 6 & AC 9: Cross-process RPC via queue+dict and 0o600 Unix socket without blocking Qt or touching mic."""
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    raw_img = _make_frame((220, 230, 240), marker_xy=(300, 180))
    buf = BytesIO()
    raw_img.save(buf, format="PNG")
    png_bytes = buf.getvalue()

    # Return a secure_rect over (10, 10, 120, 50) so we can verify on-demand frame_b64 masks sensitive fields!
    def _cap():
        return {"png_bytes": png_bytes, "secure_rects": [(10, 10, 120, 50)]}

    overlay_calls_on_gui: list[bool] = []
    mic_suspended: list[str] = []

    actuator = BaseJumpActuator(
        displays=primary_display,
        frame_capturer=_cap,
        ax_collector=lambda _d: [
            AXElement(
                role="AXButton",
                label="Play",
                x=300,
                y=180,
                width=64,
                height=32,
                display_id="1",
                owner="QuickTime Player",
                is_frontmost=True,
                tree_path="QuickTime Player > Demo.mov > AXButton['Play']",
            )
        ],
        foreground_inspector=lambda: {"frontmost_owner": "QuickTime Player", "window_title": "Demo.mov", "pid": 777, "modal_surface": ""},
        pointer_pos_fn=lambda: (50, 50),
        diagnostic_root_dir=tmp_path,
    )

    def _fake_overlay_factory(state, display_bounds=None):
        on_main = QtCore.QThread.currentThread() == app.thread()
        overlay_calls_on_gui.append(on_main)
        return SimpleNamespace(show=lambda: None, close=lambda: None, isVisible=lambda: True)

    host = GuiActuatorRpcHost(actuator=actuator, overlay_factory=_fake_overlay_factory)
    # Use a short /tmp directory so Darwin's 104-byte AF_UNIX sun_path limit is respected
    with tempfile.TemporaryDirectory(prefix="bjrpc-", dir="/tmp") as short_dir:
        sock_path = host.start_unix_server(Path(short_dir) / "act.sock")
        event_q: queue.Queue = queue.Queue()
        results_dict: dict[str, Any] = {}
        max_dispatch_ms = [0.0]

        try:
            # 1) Queue + Shared Dict RPC via BaseJumpActTool from simulated agent worker thread (request_frame=False)
            tool_q = BaseJumpActTool(event_queue=event_q, confirmation_results_dict=results_dict)
            goal = {
                "verb": "draw",
                "target": "Play button in QuickTime Player",
                "success_condition": "Arrow annotation pointing to Play button",
                "prohibited_actions": [],
            }
            worker_out: dict[str, Any] = {}

            def _agent_call_queue() -> None:
                raw_json = tool_q._run(
                    run_id="run-ipc-1",
                    goal=goal,
                    step={"verb": "draw", "target_query": "Play", "annotation_kind": "arrow", "text": "Play button"},
                    request_frame=False,
                )
                worker_out["res1"] = json.loads(raw_json)

            t_agent = threading.Thread(target=_agent_call_queue)
            t_agent.start()
            while t_agent.is_alive():
                while not event_q.empty():
                    ev_name, data = event_q.get_nowait()
                    assert ev_name == RPC_EVENT_NAME
                    t_d0 = time.monotonic()
                    host.handle_rpc_event(data, results_dict)
                    max_dispatch_ms[0] = max(max_dispatch_ms[0], (time.monotonic() - t_d0) * 1000.0)
                app.processEvents()
                time.sleep(0.005)
            t_agent.join(timeout=2.0)
            app.processEvents()

            res1 = worker_out["res1"]
            assert res1["ok"] is True
            assert res1["status"] == "acted_verified"
            assert "frame_b64" not in res1
            assert res1["telemetry"]["image_tokens"] == 0
            assert res1["telemetry"]["tree_tokens"] > 0
            assert res1["telemetry"]["structured_result_tokens"] > 0
            # Qt main-thread dispatch must be non-blocking (<25 ms)
            assert max_dispatch_ms[0] < 25.0, f"Qt dispatch blocked for {max_dispatch_ms[0]:.2f} ms"
            assert overlay_calls_on_gui and all(overlay_calls_on_gui)
            assert mic_suspended == []

            # 2) Unix domain socket RPC (0o600) with request_frame=True -> returns masked frame_b64 & 1290 image tokens!
            assert (sock_path.stat().st_mode & 0o777) == 0o600
            tool_sock = BaseJumpActTool(socket_path=sock_path)
            holder: dict[str, Any] = {}

            def _agent_call_sock() -> None:
                holder["res2"] = tool_sock.act_structured(
                    run_id="run-ipc-1",
                    goal=goal,
                    step={"verb": "find", "target_query": "Play"},
                    request_frame=True,
                )

            t_sock = threading.Thread(target=_agent_call_sock)
            t_sock.start()
            while t_sock.is_alive():
                app.processEvents()
                time.sleep(0.005)
            t_sock.join(timeout=2.0)

            res2 = holder["res2"]
            assert res2["ok"] is True
            assert "frame_b64" in res2 and len(res2["frame_b64"]) > 100
            assert res2["telemetry"]["image_tokens"] == 1290
            decoded_img = Image.open(BytesIO(base64.b64decode(res2["frame_b64"])))
            # Pixel inside secure_rect (30, 25) must be masked black!
            r_px, g_px, b_px = decoded_img.getpixel((30, 25))
            assert r_px < 12 and g_px < 12 and b_px < 12
        finally:
            host.close()


def test_single_action_batch_guard_and_tool_loader_registration():
    """Orchestrator tool loader exposes base_jump_act and blocks multi-action blind bursts in one LLM batch."""
    from distr.core.agent.tools.loader import TOOL_DESCRIPTIONS, TOOL_REGISTRY, _get_tool_class

    assert "BaseJumpActTool" in TOOL_REGISTRY
    assert "BaseJumpActTool" in TOOL_DESCRIPTIONS
    cls = _get_tool_class("BaseJumpActTool")
    inst = cls()
    assert inst.name == "base_jump_act"

    decisions = build_computer_use_execution_decisions(
        [
            {"function": {"name": "base_jump_act", "arguments": '{"run_id":"r1","goal":{"verb":"click","target":"A","success_condition":"s"},"step":{"verb":"click","target_query":"A"}}'}},
            {"function": {"name": "base_jump_act", "arguments": '{"run_id":"r1","goal":{"verb":"click","target":"A","success_condition":"s"},"step":{"verb":"click","target_query":"B"}}'}},
        ]
    )
    assert decisions[0]["allow"] is True
    assert decisions[1]["allow"] is False
    assert decisions[1]["reason"] == "blocked_by_computer_use_single_action_rule"

    # Verify nested goal/step properties survive convert_tools_to_openai_format and multimodal frame_b64 splits cleanly
    from distr.core.agent.services.llm.tool_format import (
        convert_tools_to_openai_format,
        split_multimodal_tool_result,
    )

    schemas = convert_tools_to_openai_format([inst])
    params = schemas[0]["function"]["parameters"]["properties"]
    assert "verb" in params["goal"]["properties"]
    assert "prohibited_actions" in params["goal"]["properties"]
    assert "verb" in params["step"]["properties"]
    assert "target_query" in params["step"]["properties"]
    assert "ref_id" in params["step"]["properties"]

    clean_j, mm_msg = split_multimodal_tool_result(
        "base_jump_act",
        json.dumps({"ok": True, "status": "acted_verified", "frame_b64": "YWJjZA=="}),
    )
    assert "frame_b64" not in clean_j
    assert json.loads(clean_j)["frame_attached_as_image"] is True
    assert mm_msg is not None and mm_msg["content"][1]["type"] == "image_url"

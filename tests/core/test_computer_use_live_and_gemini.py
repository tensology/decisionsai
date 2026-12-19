"""Tests for live computer-use steering, screen annotations, batched GUI actions, and Gemini Live."""

import asyncio
import base64
import json
from unittest.mock import AsyncMock

import pytest

from distr.core.agent.services.live.gemini_live_desktop import (
    DESKTOP_LIVE_FUNCTION_DECLARATIONS,
    GeminiLiveDesktopSession,
    execute_live_desktop_tool,
)
from distr.core.agent.tools.input.computer_use_live import (
    ScreenAnnotationBus,
    consume_steering_instructions,
    get_annotation_bus,
    is_computer_use_active,
    mark_computer_use_active,
    reset_steering_state,
    steer_computer_use,
)
from distr.core.workflow.step_executor.computer_use import ComputerUseStepMixin


@pytest.fixture(autouse=True)
def _clean_live_state():
    reset_steering_state()
    get_annotation_bus().clear_annotations()
    yield
    reset_steering_state()
    get_annotation_bus().clear_annotations()


def test_live_steering_queue_lifecycle():
    assert is_computer_use_active() is False
    assert steer_computer_use("make it red") is False

    mark_computer_use_active("chat:1/turn:2", True)
    assert is_computer_use_active() is True
    assert steer_computer_use("underline every Skydive") is True
    assert steer_computer_use("go faster") is True

    notes = consume_steering_instructions()
    assert notes == ["underline every Skydive", "go faster"]
    assert consume_steering_instructions() == []

    mark_computer_use_active("chat:1/turn:2", False)
    assert is_computer_use_active() is False


def test_screen_annotation_bus_notifies_and_clears():
    bus = ScreenAnnotationBus()
    snapshots = []
    bus.subscribe(lambda snap: snapshots.append(snap))

    a1 = bus.add_annotation(kind="label", text="Top Match", norm_x=0.25, norm_y=0.3, color="red", font_size=22)
    assert a1["color"] == "#ef4444"
    assert a1["font_size"] == 22
    assert len(snapshots) == 1
    assert len(bus.list_annotations()) == 1

    a2 = bus.add_annotation(
        kind="checklist",
        text="Swiss clock",
        items=[{"text": "Add minute ticks", "done": True}, {"text": "Red second hand", "done": False}],
    )
    assert len(bus.list_annotations()) == 2
    assert bus.clear_annotations(a1["id"]) == 1
    assert [x["id"] for x in bus.list_annotations()] == [a2["id"]]
    assert bus.clear_annotations() == 1
    assert bus.list_annotations() == []


def test_computer_use_executor_drag_double_click_batch_and_annotate(monkeypatch):
    calls = []

    def fake_sidecar(tool, params, timeout=10):
        calls.append((tool, params))
        return {"success": True}

    monkeypatch.setattr("distr.core.agent.tools.input.sidecar_http.call_sidecar_tool", fake_sidecar)

    executor = ComputerUseStepMixin()

    drag_res = executor._cu_execute_action({
        "type": "drag",
        "from_norm_x": 0.1,
        "from_norm_y": 0.2,
        "to_norm_x": 0.8,
        "to_norm_y": 0.6,
    })
    assert "Dragged" in drag_res
    assert calls[-1] == (
        "drag_to",
        {"from_norm_x": 0.1, "from_norm_y": 0.2, "to_norm_x": 0.8, "to_norm_y": 0.6},
    )

    batch_res = executor._cu_execute_action({
        "type": "batch",
        "actions": [
            {"type": "double_click", "norm_x": 0.5, "norm_y": 0.5},
            {"type": "type", "text": "Skydive"},
            {"type": "keys", "keys": "return"},
            {"type": "annotate", "kind": "label", "text": "Typed Skydive", "norm_x": 0.5, "norm_y": 0.4},
        ],
    })
    assert "Batch (4/4)" in batch_res
    assert len(get_annotation_bus().list_annotations()) == 1

    clear_res = executor._cu_execute_action({"type": "clear_annotations"})
    assert "Cleared 1" in clear_res
    assert get_annotation_bus().list_annotations() == []


def test_computer_use_loop_applies_live_steering_mid_run(monkeypatch):
    executor = ComputerUseStepMixin()
    seen_goals = []

    monkeypatch.setattr(executor, "_cu_capture_screenshot", lambda _w: "fake_b64")
    monkeypatch.setattr(executor, "_cu_run_post_check", lambda _cfg: (True, ""))
    monkeypatch.setattr(executor, "_cu_execute_action", lambda act: "ok")
    monkeypatch.setattr(
        "distr.core.workflow.step_executor._runtime.se",
        lambda: type("SE", (), {"_computer_use_cancelled": staticmethod(lambda **kw: False)})(),
    )

    def fake_decide(goal, screenshot_b64, iteration_log, iteration):
        seen_goals.append(goal)
        if iteration == 0:
            # Simulate user speaking mid-run while action 0 executes.
            assert steer_computer_use("also make it red") is True
            return {"type": "click", "norm_x": 0.5, "norm_y": 0.5, "description": "click canvas"}
        return {"type": "finished", "reason": "Done with red styling."}

    monkeypatch.setattr(executor, "_cu_decide_action", fake_decide)

    out = executor._run_computer_use(
        {"id": 0, "instruction": "Draw a circle"},
        {"goal": "Draw a circle", "max_iterations": 5},
    )
    assert out["passed"] is True
    assert len(seen_goals) == 2
    assert "Live user update: also make it red" in seen_goals[1]
    assert is_computer_use_active() is False


def test_gemini_live_desktop_session_setup_and_tool_dispatch():
    sidecar_calls = []

    def fake_sidecar(tool, params, timeout=10):
        sidecar_calls.append((tool, params))
        return {"success": True}

    texts = []
    audios = []
    session = GeminiLiveDesktopSession(
        api_key="test-gemini-key",
        model="gemini-2.5-flash-native-audio-preview-12-2025",
        fps=1.5,
        on_text=texts.append,
        on_audio=audios.append,
        sidecar_caller=fake_sidecar,
    )
    setup = session.build_setup_payload()
    decl_names = {d["name"] for d in setup["setup"]["tools"][0]["functionDeclarations"]}
    assert {"click", "drag", "type_text", "press_keys", "scroll", "launch_app", "annotate_screen", "clear_annotations"} <= decl_names

    fake_ws = AsyncMock()
    session._ws = fake_ws
    session._running = True

    async def _run():
        await session.handle_server_message({
            "toolCall": {
                "functionCalls": [
                    {"id": "fc-1", "name": "drag", "args": {"from_norm_x": 0.2, "from_norm_y": 0.2, "to_norm_x": 0.7, "to_norm_y": 0.7}},
                    {"id": "fc-2", "name": "annotate_screen", "args": {"kind": "label", "text": "Bullish", "norm_x": 0.6, "norm_y": 0.2, "color": "green"}},
                ]
            }
        })
        await session.handle_server_message({
            "serverContent": {
                "modelTurn": {
                    "parts": [
                        {"text": "Done dragging."},
                        {"inlineData": {"mimeType": "audio/pcm", "data": base64.b64encode(b"pcm-bytes").decode()}},
                    ]
                }
            }
        })
        await session.stop()

    asyncio.run(_run())

    assert sidecar_calls[0][0] == "drag_to"
    sent_payload = json.loads(fake_ws.send.call_args[0][0])
    responses = sent_payload["toolResponse"]["functionResponses"]
    assert [r["id"] for r in responses] == ["fc-1", "fc-2"]
    assert all(r["response"]["ok"] for r in responses)
    assert texts == ["Done dragging."]
    assert audios == [b"pcm-bytes"]
    assert get_annotation_bus().list_annotations() == []

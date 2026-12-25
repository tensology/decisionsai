"""Acceptance and before/after measurement suite for the Base Jump Narrow Split:
- Work Item 1: Single-extraction immutable RunGoal (<=250-token ceiling, zero AX/screen) + Pre-Action Goal Gate + correction path & anti-retry-loop guard + permissive weak-match logging.
- Work Item 2: Default ambiguity_policy='ask' + Stage 2 vision candidate arrays (label, bbox, confidence) + low-confidence guessing guard + three-way provenance (unique/acted, ambiguous/asked -> act on answer, missing/stopped).
- Work Item 3: Mandatory Post-Action Verifier (WindowControl.visual_changed + stateless cheap-text RunGoal.success_condition check) returning {state_changed, goal_verified, detail} + hard speech/caption blocker before verifier result exists or when state_changed=false / goal_verified=false.
- Work Item 4: Paired Before-vs-After quantitative measurements from the 3-layer logging record.
"""

from __future__ import annotations

import asyncio
import base64
from io import BytesIO
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from PIL import Image
from PySide6 import QtWidgets

from distr.core.agent.services.live.diagnostic_log import (
    GOAL_EXTRACTION_TOKEN_CEILING,
    RunGoal,
    _cli_main,
    assemble_run_timeline,
    evaluate_pre_action_goal_gate,
    extract_run_goal_async,
    measure_diagnostic_runs,
)
from distr.core.agent.services.live.target_resolver import (
    AXElement,
    LiveTargetResolver,
    _call_configured_cheap_text_model,
)
from distr.core.agent.services.s2s.gemini_live_duplex import LiveDuplexEvent
from distr.gui.oracle.live_panel import (
    LiveDisplayOption,
    LiveMicOption,
    LiveSessionSelection,
)
from distr.gui.oracle.live_runtime import (
    LiveAudioOutputSink,
    LiveDesktopRuntimeBridge,
    compute_union_bounds,
)


def _display() -> LiveDisplayOption:
    return LiveDisplayOption("1", "Built-in Retina Display", 1512, 982, 0, 0, is_primary=True, scale_factor=2.0)


def _selection(*, goal: str = "", desktop_control: bool = True) -> LiveSessionSelection:
    return LiveSessionSelection(
        provider="gemini",
        model="gemini-live-duplex-1",
        model_label="Gemini Live Duplex 1",
        model_implemented=True,
        displays=(_display(),),
        microphone=LiveMicOption("default", "MacBook Pro Microphone"),
        system_audio=False,
        desktop_control=desktop_control,
        output_device="System Default",
        initial_goal=goal,
    )


def _programmable_capture_factory(rgb_state: list[tuple[int, int, int]]):
    """Capture callable whose pixel color changes only when rgb_state[0] is mutated."""
    def _factory(_displays):
        def _capture():
            img = Image.new("RGB", (320, 180), rgb_state[0])
            buf = BytesIO()
            img.save(buf, format="PNG")
            return {
                "data": base64.b64encode(buf.getvalue()).decode("ascii"),
                "mime_type": "image/png",
                "display_id": "1",
                "secure_rects": [],
            }
        return _capture
    return _factory


def test_goal_lock_immutability_token_ceiling_no_ax_dump_and_no_invented_prohibitions(tmp_path: Path):
    """AC 1 & AC 6: RunGoal extracts once on transcript_user.final, stays immutable, sends zero AX/screen, <=250 tokens."""
    # 1) Wire-level check on _call_configured_cheap_text_model + extract_run_goal_async fallback
    sent_payloads: list[dict[str, Any]] = []

    class FakeCompletions:
        async def create(self, **kwargs):
            sent_payloads.append(kwargs)
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            # Intentionally include an unstated prohibition ("delete") to prove harness strips it!
                            content='{"verb":"edit","target":"Subject field","success_condition":"Subject field reads Q4 Budget","prohibited_actions":["delete","close"]}'
                        )
                    )
                ],
                usage=SimpleNamespace(prompt_tokens=94, completion_tokens=38, total_tokens=132),
            )

    class FakeAsyncOpenAI:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.chat = SimpleNamespace(completions=FakeCompletions())

        async def close(self):
            return None

    fake_settings = {
        "orchestrator_validator_provider": "openrouter",
        "orchestrator_validator_model": "deepseek/deepseek-v4.1-flash-1214",
        "openrouter_key": "sk-test-fixture",
    }

    with patch("openai.AsyncOpenAI", FakeAsyncOpenAI):
        goal, meta = asyncio.run(
            extract_run_goal_async(
                "I need the subject box to read Q4 Budget Report instead",
                allow_desktop_control=True,
                llm_caller=lambda prompt, max_tokens=96: _call_configured_cheap_text_model(
                    prompt, max_tokens=max_tokens, settings=fake_settings
                ),
            )
        )

    assert len(sent_payloads) == 1
    wire = sent_payloads[0]
    assert wire["model"] == "deepseek/deepseek-v4.1-flash-1214"
    assert wire["max_tokens"] <= 96
    wire_json = json.dumps(wire["messages"])
    for forbidden in ("AXWindow", "AXWebArea", "AXRole", "AXChildren", "image_url", "data:image/"):
        assert forbidden not in wire_json

    assert meta["source"] == "llm_json"
    assert meta["ax_dump_sent"] is False
    assert meta["screen_sent"] is False
    assert 0 < meta["tokens_total"] <= GOAL_EXTRACTION_TOKEN_CEILING
    assert meta["within_ceiling"] is True
    assert goal.verb == "edit"
    assert "Subject" in goal.target
    # Unstated prohibitions ("delete", "close") were NOT stated by the operator -> MUST NOT be invented!
    assert "delete" not in goal.prohibited_actions
    assert "close" not in goal.prohibited_actions

    # 2) Live session immutability: phatic mic-check ignored, first task final locks once, subsequent finals cannot mutate
    rgb = [(30, 40, 50)]
    done = threading.Event()
    bridge = LiveDesktopRuntimeBridge(
        session_factory=None,
        api_key_resolver=lambda _p: "fake-key",
        display_capture_factory=_programmable_capture_factory(rgb),
        mic_stream_factory=None,
        tool_executor=lambda _n, _a: {"ok": True},
        require_foreground_approval=False,
        background_only_pointer=True,
        diagnostic_root_dir=tmp_path,
        overlay_factory=lambda state, **kw: None,
        caption_factory=lambda: None,
    )

    class ImmutabilitySession:
        def __init__(self) -> None:
            self.q: asyncio.Queue[LiveDuplexEvent | None] = asyncio.Queue()

        async def connect(self) -> None:
            self.q.put_nowait(LiveDuplexEvent("created", {"interaction_id": "imm-1"}))
            asyncio.create_task(self._drive())

        async def _drive(self) -> None:
            # Opening phatic mic check must NOT lock RunGoal
            self.q.put_nowait(LiveDuplexEvent("transcript_user", {"text": "Yo, can you hear me?", "final": True}))
            await asyncio.sleep(0.03)
            assert bridge.diagnostic_recorder.goal_locked is False

            # First real task utterance locks RunGoal once
            self.q.put_nowait(
                LiveDuplexEvent(
                    "transcript_user",
                    {"text": "Draw an arrow on the black LP ES-6 Cowbell without closing tabs", "final": True},
                )
            )
            await asyncio.sleep(0.03)
            assert bridge.diagnostic_recorder.goal_locked is True
            locked_first = bridge.diagnostic_recorder.goal
            assert locked_first.verb == "draw"
            assert "close" in locked_first.prohibited_actions

            # Second user utterance attempts to mutate goal mid-run -> RunGoal MUST stay immutable
            self.q.put_nowait(
                LiveDuplexEvent(
                    "transcript_user",
                    {"text": "Open Facebook and close all browser tabs now", "final": True},
                )
            )
            await asyncio.sleep(0.03)
            assert bridge.diagnostic_recorder.goal == locked_first
            assert bridge.diagnostic_recorder.lock_goal(RunGoal.from_input("Open Finder")) is False
            done.set()
            self.q.put_nowait(LiveDuplexEvent("closed", {}))

        async def send_audio_pcm(self, _pcm: bytes) -> None:
            return None

        async def send_video_frame(self, _img: Any) -> None:
            return None

        async def send_tool_result(self, *_a: Any, **_kw: Any) -> None:
            return None

        async def events(self):
            while True:
                ev = await self.q.get()
                if ev is None:
                    return
                yield ev

        async def close(self) -> None:
            self.q.put_nowait(None)

    sess = ImmutabilitySession()
    bridge._session_factory = lambda *_a, **_kw: sess

    async def fake_mic(_mic, stop_flag):
        yield b"\x00\x00" * 160
        while not stop_flag.is_set():
            await asyncio.sleep(0.05)

    bridge._mic_stream_factory = fake_mic
    try:
        bridge.start(_selection(goal=""))
        assert done.wait(timeout=5.0)
    finally:
        bridge.stop("user_stopped")

    assembled = assemble_run_timeline(bridge.diagnostic_recorder.run_dir)
    assert assembled["goal"]["verb"] == "draw"
    assert assembled["goal_extraction"]["ax_dump_sent"] is False
    assert assembled["goal_extraction"]["tokens_total"] <= GOAL_EXTRACTION_TOKEN_CEILING


def test_pre_action_goal_gate_refuses_contradictions_and_drives_correction_without_retry_loop(tmp_path: Path):
    """AC 2 & AC 3: Pre-action gate refuses draw->click and edit->navigate_away, names contradicted field, and corrects course."""
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    rgb = [(25, 35, 45)]
    executed_os_tools: list[tuple[str, dict[str, Any]]] = []

    ax_items = [
        AXElement(
            role="AXLink",
            label="LP ES-6 Salsa Cowbell",
            x=420,
            y=340,
            width=180,
            height=42,
            display_id="1",
            owner="Brave Browser",
            is_frontmost=True,
        ),
        AXElement(
            role="AXLink",
            label="Pricing Page",
            x=200,
            y=90,
            width=100,
            height=28,
            display_id="1",
            owner="Brave Browser",
            is_frontmost=True,
        ),
        AXElement(
            role="AXTextField",
            label="Subject field",
            x=520,
            y=240,
            width=320,
            height=34,
            display_id="1",
            owner="Brave Browser",
            is_frontmost=True,
        ),
    ]

    # Part A: Goal verb == "draw" -> controller tries click -> refused naming contradicted_goal_field="verb" -> corrects to annotate_screen!
    resolver = LiveTargetResolver(
        (_display(),),
        display_bounds=compute_union_bounds((_display(),)),
        ax_collector=lambda _d: ax_items,
    )
    bridge = LiveDesktopRuntimeBridge(
        session_factory=None,
        api_key_resolver=lambda _p: "fake-key",
        display_capture_factory=_programmable_capture_factory(rgb),
        mic_stream_factory=None,
        tool_executor=lambda name, a: executed_os_tools.append((name, dict(a))) or {"ok": True},
        require_foreground_approval=False,
        background_only_pointer=True,
        target_resolver=resolver,
        diagnostic_root_dir=tmp_path / "draw_gate",
        overlay_factory=lambda state, **kw: None,
        caption_factory=lambda: None,
    )

    done_draw = threading.Event()
    seen_results: list[dict[str, Any]] = []

    class DrawCorrectionSession:
        def __init__(self) -> None:
            self.q: asyncio.Queue[LiveDuplexEvent | None] = asyncio.Queue()
            self._waiter: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        async def connect(self) -> None:
            self.q.put_nowait(LiveDuplexEvent("created", {"interaction_id": "draw-1"}))
            asyncio.create_task(self._drive())

        async def _call(self, cid: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
            self.q.put_nowait(LiveDuplexEvent("tool_call", {"call_id": cid, "name": name, "arguments": args}))
            res = await asyncio.wait_for(self._waiter.get(), timeout=4.0)
            seen_results.append(res)
            return res

        async def _drive(self) -> None:
            self.q.put_nowait(
                LiveDuplexEvent("transcript_user", {"text": "I want you to draw out the LP ES-6 Salsa Cowbell", "final": True})
            )
            await asyncio.sleep(0.02)
            # Step 1: Controller mistakenly attempts click -> refused pre-action!
            r1 = await self._call("d1", "click", {"target": "LP ES-6 Salsa Cowbell"})
            assert r1["ok"] is False
            assert r1["refused_by_goal_gate"] is True
            assert r1["contradicted_goal_field"] == "verb"
            assert r1["contradicted_goal_value"] == "draw"
            assert "annotate_screen" in r1["allowed_tools_for_goal"]
            # Reactive controller reads allowed_tools_for_goal / suggested_correction and switches to annotate_screen (no retry loop!)
            next_tool = r1["allowed_tools_for_goal"][0]
            r2 = await self._call("d2", next_tool, {"kind": "arrow", "target": "LP ES-6 Salsa Cowbell", "text": "Recommended"})
            assert r2["ok"] is True
            assert r2["state_changed"] is True
            assert r2["goal_verified"] is True
            done_draw.set()
            self.q.put_nowait(LiveDuplexEvent("closed", {}))

        async def send_audio_pcm(self, _pcm: bytes) -> None:
            return None

        async def send_video_frame(self, _img: Any) -> None:
            return None

        async def send_tool_result(self, _cid: str, _name: str, result: Any, *, is_error: bool = False) -> None:
            self._waiter.put_nowait(dict(result or {}))

        async def events(self):
            while True:
                ev = await self.q.get()
                if ev is None:
                    return
                yield ev

        async def close(self) -> None:
            self.q.put_nowait(None)

    draw_sess = DrawCorrectionSession()
    bridge._session_factory = lambda *_a, **_kw: draw_sess

    async def fake_mic(_mic, stop_flag):
        yield b"\x00\x00" * 160
        while not stop_flag.is_set():
            await asyncio.sleep(0.05)

    bridge._mic_stream_factory = fake_mic
    try:
        bridge.start(_selection(goal=""))
        assert done_draw.wait(timeout=6.0)
    finally:
        bridge.stop("user_stopped")
        app.processEvents()

    # Zero click calls ever reached OS tool_executor; only annotate_screen executed!
    assert [t for t, _ in executed_os_tools] == ["annotate_screen"]
    rec_draw = assemble_run_timeline(bridge.diagnostic_recorder.run_dir)
    assert rec_draw["summary"]["goal_gate_counts"]["refused"] == 1
    assert rec_draw["timeline"][0]["decision_record"]["goal_gate"]["contradicted_field"] == "verb"
    assert rec_draw["timeline"][1]["decision_record"]["goal_gate"]["decision"] == "allowed_strong_match"

    # Part B: Field-edit goal refuses navigate-away (tab switch, AXLink click, cmd+r reload, stubborn retry circuit-breaker)
    # while allowing legitimate field focus click + type_text, and weak-match scroll under coarse verb!
    rec_edit = bridge._last_recorder.__class__(
        goal="Edit the Subject field to Q4 Budget",
        root_dir=tmp_path / "edit_gate",
        frame_capturer=lambda: Image.new("RGB", (320, 180), rgb[0]),
    )
    executed_edit: list[str] = []

    def _edit_exec(name: str, a: dict[str, Any]) -> dict[str, Any]:
        executed_edit.append(name)
        rgb[0] = (rgb[0][0] + 40, 80, 120)
        return {"ok": True, "text_verified": name == "type_text"}

    bridge_edit = LiveDesktopRuntimeBridge(
        tool_executor=_edit_exec,
        require_foreground_approval=False,
        background_only_pointer=True,
        target_resolver=resolver,
        diagnostic_root_dir=tmp_path / "edit_gate",
    )
    ex_edit = bridge_edit._build_pinned_executor(_selection(goal="Edit the Subject field to Q4 Budget"), recorder=rec_edit)

    # 1. Tab navigation refused
    nav_tab = asyncio.run(ex_edit("select_browser_tab", {"name": "Facebook"}))
    assert nav_tab["ok"] is False and nav_tab["refused_by_goal_gate"] is True
    assert nav_tab["contradicted_goal_field"] == "verb" and nav_tab["contradicted_goal_value"] == "edit"

    # 2. Clicking an AXLink ("Pricing Page") that navigates away is refused AFTER AX role resolution, BEFORE click!
    nav_link = asyncio.run(ex_edit("click", {"target": "Pricing Page"}))
    assert nav_link["ok"] is False and nav_link["refused_by_goal_gate"] is True
    assert nav_link["contradicted_goal_field"] == "verb"

    # 3. Reload shortcut cmd+r refused; stubborn duplicate retry immediately trips retry_loop_prevented!
    reload_1 = asyncio.run(ex_edit("press_keys", {"keys": "cmd+r"}))
    reload_2 = asyncio.run(ex_edit("press_keys", {"keys": "cmd+r"}))
    assert reload_1["reason"] == "goal_gate_refused" and reload_1["retry_loop_prevented"] is False
    assert reload_2["reason"] == "goal_gate_retry_loop_halted" and reload_2["retry_loop_prevented"] is True

    # 4. Legitimate click on Subject AXTextField + type_text succeeds!
    focus_ok = asyncio.run(ex_edit("click", {"target": "Subject field"}))
    type_ok = asyncio.run(ex_edit("type_text", {"text": "Q4 Budget"}))
    assert focus_ok["ok"] is True
    assert type_ok["ok"] is True and type_ok["state_changed"] is True and type_ok["goal_verified"] is True
    assert executed_edit == ["click", "type_text"]

    # 5. Weak-match check: scroll under "open" goal is permitted with weak_match=True (never over-blocked)
    weak_gate = evaluate_pre_action_goal_gate(
        RunGoal.from_input("Open the Happy Birthday email"),
        tool_name="scroll",
        args={"direction": "down", "amount": 4},
    )
    assert weak_gate["allowed"] is True
    assert weak_gate["decision"] == "allowed_weak_match"
    assert weak_gate["weak_match"] is True


def test_stage2_candidate_arrays_default_ask_policy_confidence_guard_and_three_outcomes(tmp_path: Path):
    """AC 4: Default policy is 'ask'; Stage 2 returns candidate arrays with confidence guard; all 3 outcomes recorded in 1 run."""
    disp = _display()
    bounds = compute_union_bounds((disp,))

    # Verify new defaults on both LiveTargetResolver and LiveDesktopRuntimeBridge
    default_resolver = LiveTargetResolver((disp,), display_bounds=bounds, ax_collector=lambda _d: [])
    default_bridge = LiveDesktopRuntimeBridge()
    assert default_resolver.ambiguity_policy == "ask"
    assert default_bridge._ambiguity_policy == "ask"

    # Stage 2 vision grounder returning candidate arrays (empty AX tree simulating custom GPU/visual UI)
    async def stage2_vision(_img: Any, prompt: str) -> str:
        if '"Faint Ghost Icon"' in prompt:
            # Single candidate at LOW confidence (0.41 < 0.65) -> guessing, MUST report missing and stop!
            return json.dumps({
                "candidates": [
                    {"label": "Faint Ghost Icon", "bbox": [110, 120, 150, 160], "confidence": 0.41}
                ]
            })
        if '"Cowbell Listing"' in prompt:
            # Multiple credible candidates -> MUST ask 1 question naming candidates, NOT click!
            return json.dumps({
                "candidates": [
                    {"label": "Black LP ES-6 Cowbell", "bbox": [140, 300, 320, 460], "confidence": 0.93},
                    {"label": "Brushed Steel Pearl Cowbell", "bbox": [540, 300, 720, 460], "confidence": 0.89},
                ]
            })
        if '"Search Submit"' in prompt:
            # Single high-confidence candidate -> act immediately and record unique!
            return json.dumps({
                "candidates": [
                    {"label": "Search Submit Button", "bbox": [800, 120, 880, 160], "confidence": 0.95}
                ]
            })
        return '{"candidates": []}'

    rgb = [(40, 50, 60)]
    clicks_sent: list[tuple[int, int]] = []

    def _exec(name: str, a: dict[str, Any]) -> dict[str, Any]:
        if name == "click":
            clicks_sent.append((int(a["x"]), int(a["y"])))
            rgb[0] = (rgb[0][0] + 45, 110, 90)
        return {"ok": True}

    resolver = LiveTargetResolver(
        (disp,),
        display_bounds=bounds,
        get_latest_frame=lambda: Image.new("RGB", (1512, 982), rgb[0]),
        ax_collector=lambda _d: [],  # Force Stage 2 vision grounding on every lookup
        vision_caller=stage2_vision,
    )
    bridge = LiveDesktopRuntimeBridge(
        session_factory=None,
        api_key_resolver=lambda _p: "fake-key",
        display_capture_factory=_programmable_capture_factory(rgb),
        mic_stream_factory=None,
        tool_executor=_exec,
        require_foreground_approval=False,
        background_only_pointer=True,
        target_resolver=resolver,
        diagnostic_root_dir=tmp_path,
        overlay_factory=lambda state, **kw: None,
        caption_factory=lambda: None,
    )

    done = threading.Event()
    results_by_id: dict[str, dict[str, Any]] = {}

    class ThreeOutcomeVisionSession:
        def __init__(self) -> None:
            self.q: asyncio.Queue[LiveDuplexEvent | None] = asyncio.Queue()
            self._waiter: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()

        async def connect(self) -> None:
            self.q.put_nowait(LiveDuplexEvent("created", {"interaction_id": "s2-cand"}))
            asyncio.create_task(self._drive())

        async def _step(self, cid: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
            self.q.put_nowait(LiveDuplexEvent("tool_call", {"call_id": cid, "name": tool, "arguments": args}))
            _, res = await asyncio.wait_for(self._waiter.get(), timeout=4.0)
            results_by_id[cid] = res
            return res

        async def _drive(self) -> None:
            self.q.put_nowait(
                LiveDuplexEvent("transcript_user", {"text": "Open the Black LP ES-6 Cowbell listing", "final": True})
            )
            await asyncio.sleep(0.02)

            # Outcome 1: Low-confidence single candidate (0.41) -> rejected as missing + stopped (0 clicks)
            r_miss = await self._step("v1", "click", {"target": "Faint Ghost Icon"})
            assert r_miss["ok"] is False and r_miss["reason"] == "target_not_found"

            # Outcome 2: Multiple credible Stage 2 candidates -> ambiguous + asked (0 clicks, names both candidates)
            r_ambig = await self._step("v2", "click", {"target": "Cowbell Listing"})
            assert r_ambig["ok"] is False and r_ambig["reason"] == "ambiguous_target"
            assert r_ambig["asked_clarification"] is True
            assert len(r_ambig["candidates"]) == 2
            assert all("bbox" in c and "confidence" in c and "label" in c for c in r_ambig["candidates"])
            assert "Black LP ES-6 Cowbell" in r_ambig["clarification_question"]
            assert "Brushed Steel Pearl Cowbell" in r_ambig["clarification_question"]

            # Agent asks the single question; operator replies "The black LP ES-6 one"
            self.q.put_nowait(
                LiveDuplexEvent("transcript_model", {"text": r_ambig["clarification_question"], "final": True})
            )
            await asyncio.sleep(0.02)
            self.q.put_nowait(
                LiveDuplexEvent("transcript_user", {"text": "The Black LP ES-6 one", "final": True})
            )
            await asyncio.sleep(0.02)

            # Outcome 3: Follow-up resolves uniquely to candidate #1 -> unique + acted!
            r_uniq = await self._step("v3", "click", {"target": "Black LP ES-6"})
            assert r_uniq["ok"] is True
            assert r_uniq["state_changed"] is True
            assert r_uniq["goal_verified"] is True

            # Outcome 4 (also test explicit stop policy in the same run so all 3 behaviors appear in run summary!)
            r_stop = await self._step("v4", "click", {"target": "Cowbell Listing", "on_ambiguity": "stop"})
            assert r_stop["ok"] is False and r_stop["reason"] == "ambiguous_target_stopped"

            done.set()
            self.q.put_nowait(LiveDuplexEvent("closed", {}))

        async def send_audio_pcm(self, _pcm: bytes) -> None:
            return None

        async def send_video_frame(self, _img: Any) -> None:
            return None

        async def send_tool_result(self, cid: str, _name: str, result: Any, *, is_error: bool = False) -> None:
            self._waiter.put_nowait((cid, dict(result or {})))

        async def events(self):
            while True:
                ev = await self.q.get()
                if ev is None:
                    return
                yield ev

        async def close(self) -> None:
            self.q.put_nowait(None)

    sess = ThreeOutcomeVisionSession()
    bridge._session_factory = lambda *_a, **_kw: sess

    async def fake_mic(_mic, stop_flag):
        yield b"\x00\x00" * 160
        while not stop_flag.is_set():
            await asyncio.sleep(0.05)

    bridge._mic_stream_factory = fake_mic
    try:
        bridge.start(_selection(goal=""))
        assert done.wait(timeout=6.0)
    finally:
        bridge.stop("user_stopped")

    # Only ONE click ever fired (on the disambiguated unique candidate v3!)
    assert len(clicks_sent) == 1
    expected_x = round((230.0 / 1000.0) * (1512 - 1))
    expected_y = round((380.0 / 1000.0) * (982 - 1))
    assert abs(clicks_sent[0][0] - expected_x) <= 2 and abs(clicks_sent[0][1] - expected_y) <= 2

    rec = assemble_run_timeline(bridge.diagnostic_recorder.run_dir)
    steps = {s["step_index"]: s for s in rec["timeline"]}
    # Step 1: low-confidence single candidate -> missing / stopped
    assert steps[1]["decision_record"]["target_match_status"] == "missing"
    assert steps[1]["decision_record"]["agent_behavior"] == "stopped"
    # Step 2: 2 credible Stage 2 candidates -> ambiguous / asked
    assert steps[2]["decision_record"]["target_match_status"] == "ambiguous"
    assert steps[2]["decision_record"]["agent_behavior"] == "asked"
    assert steps[2]["decision_record"]["guessed_on_ambiguity"] is False
    # Step 3: disambiguated -> unique / acted
    assert steps[3]["decision_record"]["target_match_status"] == "unique"
    assert steps[3]["decision_record"]["agent_behavior"] == "acted"
    # Step 4: explicit stop -> ambiguous / stopped
    assert steps[4]["decision_record"]["target_match_status"] == "ambiguous"
    assert steps[4]["decision_record"]["agent_behavior"] == "stopped"
    assert rec["summary"]["agent_behaviors"] == {"acted": 1, "asked": 1, "stopped": 2}
    assert rec["summary"]["target_match_statuses"] == {"unique": 1, "ambiguous": 2, "missing": 1}


def test_mandatory_post_action_verifier_and_speech_claim_gate(tmp_path: Path):
    """AC 5: Verifier runs WindowControl.visual_changed + cheap-text check; blocks spoken success claims before verifier or when state_changed=false."""
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    rgb = [(50, 50, 50)]
    action_mode = ["no_change"]  # "no_change" -> "wrong_page" -> "goal_done"
    verifier_prompts: list[str] = []
    captions_shown: list[str] = []
    events_emitted: list[LiveDuplexEvent] = []

    class FakeAudioStream:
        def __init__(self, **_kw):
            pass
        def start(self):
            pass
        def abort(self):
            pass
        def close(self):
            pass

    sinks: list[LiveAudioOutputSink] = []

    def make_sink() -> LiveAudioOutputSink:
        s = LiveAudioOutputSink(stream_factory=FakeAudioStream)
        sinks.append(s)
        return s

    class FakeCaption:
        def show_caption(self, text: str) -> None:
            captions_shown.append(text)
        def hide_caption(self) -> None:
            pass
        def isVisible(self) -> bool:
            return bool(captions_shown)
        def close(self) -> None:
            pass

    async def cheap_text_verifier(prompt: str, max_tokens: int = 80) -> tuple[str, dict[str, Any]]:
        verifier_prompts.append(prompt)
        usage = {
            "provider": "openrouter",
            "model": "deepseek/deepseek-v4.1-flash-1214",
            "tokens_in": 168,
            "tokens_out": 24,
            "tokens_total": 192,
            "cost_usd": round((168 * 0.28 + 24 * 0.42) / 1_000_000.0, 8),
        }
        if action_mode[0] == "no_change":
            # Even if LLM tried to claim true when state_changed is false, harness MUST force goal_verified=False!
            return '{"goal_verified": true, "detail": "Hallucinated open despite static pixels"}', usage
        if action_mode[0] == "wrong_page":
            return '{"goal_verified": false, "detail": "Inbox preview highlighted, full message not open"}', usage
        return '{"goal_verified": true, "detail": "Ster-Kinekor Happy Birthday email is open"}', usage

    click_gate = asyncio.Event()

    async def controlled_exec(_name: str, _args: dict[str, Any]) -> dict[str, Any]:
        await click_gate.wait()
        if action_mode[0] == "wrong_page":
            rgb[0] = (140, 60, 60)
        elif action_mode[0] == "goal_done":
            rgb[0] = (40, 180, 90)
        return {"ok": True}

    ax_els = [
        AXElement(role="AXRow", label="Ster-Kinekor Happy Birthday", x=500, y=280, width=360, height=38, display_id="1", is_frontmost=True)
    ]
    resolver = LiveTargetResolver((_display(),), display_bounds=compute_union_bounds((_display(),)), ax_collector=lambda _d: ax_els)

    bridge = LiveDesktopRuntimeBridge(
        session_factory=None,
        api_key_resolver=lambda _p: "fake-key",
        display_capture_factory=_programmable_capture_factory(rgb),
        mic_stream_factory=None,
        audio_output_sink_factory=make_sink,
        speak_replies=True,
        tool_executor=controlled_exec,
        require_foreground_approval=False,
        background_only_pointer=True,
        target_resolver=resolver,
        verifier_caller=cheap_text_verifier,
        diagnostic_root_dir=tmp_path,
        overlay_factory=lambda state, **kw: None,
        caption_factory=FakeCaption,
    )
    bridge.event_received.connect(events_emitted.append)

    done = threading.Event()

    class VerifierGateSession:
        def __init__(self) -> None:
            self.q: asyncio.Queue[LiveDuplexEvent | None] = asyncio.Queue()
            self._waiter: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        async def connect(self) -> None:
            self.q.put_nowait(LiveDuplexEvent("created", {"interaction_id": "verif-1"}))
            asyncio.create_task(self._drive())

        async def _drive(self) -> None:
            self.q.put_nowait(
                LiveDuplexEvent("transcript_user", {"text": "Open the Ster-Kinekor Happy Birthday email", "final": True})
            )
            await asyncio.sleep(0.02)

            # 1) Premature success claim WHILE click is still in flight (BEFORE verifier result exists!)
            click_gate.clear()
            self.q.put_nowait(
                LiveDuplexEvent("tool_call", {"call_id": "m1", "name": "click", "arguments": {"target": "Ster-Kinekor Happy Birthday"}})
            )
            await asyncio.sleep(0.02)
            self.q.put_nowait(LiveDuplexEvent("audio", {"pcm": b"\x22\x00" * 240, "sample_rate": 24000}))
            self.q.put_nowait(
                LiveDuplexEvent("transcript_model", {"text": "There we go, it's open on your screen!", "final": True})
            )
            await asyncio.sleep(0.02)
            assert sinks[0].buffered_bytes() == 0  # Audio muted while tool unverified!

            # Release click #1 with NO screen pixel change -> state_changed=False, goal_verified=False!
            click_gate.set()
            r1 = await asyncio.wait_for(self._waiter.get(), timeout=4.0)
            assert r1["state_changed"] is False
            assert r1["goal_verified"] is False
            assert isinstance(r1["detail"], str) and len(r1["detail"]) > 0

            # 2) Post-tool spoken success claim when state_changed=False -> MUST BE BLOCKED!
            self.q.put_nowait(LiveDuplexEvent("audio", {"pcm": b"\x33\x00" * 240, "sample_rate": 24000}))
            self.q.put_nowait(
                LiveDuplexEvent("transcript_model", {"text": "Yeah, it's open now. Done.", "final": True})
            )
            await asyncio.sleep(0.03)
            assert sinks[0].buffered_bytes() == 0  # Flushed immediately on state_changed=False block!

            # Honest non-success diagnostic / question IS allowed when state_changed=False
            self.q.put_nowait(
                LiveDuplexEvent("transcript_model", {"text": "Single click did not open it; trying double click.", "final": True})
            )
            await asyncio.sleep(0.03)

            # 3) Click #2 changes pixels to wrong view -> state_changed=True, goal_verified=False -> success claim STILL blocked!
            action_mode[0] = "wrong_page"
            self.q.put_nowait(
                LiveDuplexEvent("tool_call", {"call_id": "m2", "name": "click", "arguments": {"target": "Ster-Kinekor Happy Birthday"}})
            )
            r2 = await asyncio.wait_for(self._waiter.get(), timeout=4.0)
            assert r2["state_changed"] is True
            assert r2["goal_verified"] is False
            assert r2["verifier"]["next_step"] == "correction_attempt"
            self.q.put_nowait(
                LiveDuplexEvent("transcript_model", {"text": "You're all set!", "final": True})
            )
            await asyncio.sleep(0.03)

            # 4) Correction double_click changes pixels AND cheap-text verifier confirms goal_verified=True -> "Done." ALLOWED!
            action_mode[0] = "goal_done"
            self.q.put_nowait(
                LiveDuplexEvent(
                    "tool_call",
                    {"call_id": "m3", "name": "click", "arguments": {"action": "double_click", "target": "Ster-Kinekor Happy Birthday"}},
                )
            )
            r3 = await asyncio.wait_for(self._waiter.get(), timeout=4.0)
            assert r3["state_changed"] is True
            assert r3["goal_verified"] is True
            self.q.put_nowait(LiveDuplexEvent("audio", {"pcm": b"\x44\x00" * 240, "sample_rate": 24000}))
            self.q.put_nowait(LiveDuplexEvent("transcript_model", {"text": "Done.", "final": True}))
            await asyncio.sleep(0.04)
            assert sinks[0].buffered_bytes() == 480  # Allowed after verifier confirmed!

            done.set()
            self.q.put_nowait(LiveDuplexEvent("closed", {}))

        async def send_audio_pcm(self, _pcm: bytes) -> None:
            return None

        async def send_video_frame(self, _img: Any) -> None:
            return None

        async def send_tool_result(self, _cid: str, _name: str, result: Any, *, is_error: bool = False) -> None:
            self._waiter.put_nowait(dict(result or {}))

        async def events(self):
            while True:
                ev = await self.q.get()
                if ev is None:
                    return
                yield ev

        async def close(self) -> None:
            self.q.put_nowait(None)

    sess = VerifierGateSession()
    bridge._session_factory = lambda *_a, **_kw: sess

    async def fake_mic(_mic, stop_flag):
        yield b"\x00\x00" * 160
        while not stop_flag.is_set():
            await asyncio.sleep(0.05)

    bridge._mic_stream_factory = fake_mic
    try:
        bridge.start(_selection(goal=""))
        assert done.wait(timeout=6.0)
        app.processEvents()
    finally:
        bridge.stop("user_stopped")
        app.processEvents()

    assert len(verifier_prompts) == 3
    blocked_reasons = [e.data["reason"] for e in events_emitted if e.kind == "speech_blocked"]
    assert blocked_reasons == ["before_verifier_result", "state_changed_false", "goal_verified_false"]
    # False claims NEVER appeared in captions; only honest retry status + verified "Done." appeared!
    for forbidden_caption in ("There we go", "it's open now", "You're all set"):
        assert all(forbidden_caption not in c for c in captions_shown)
    assert "Done." in captions_shown

    rec = assemble_run_timeline(bridge.diagnostic_recorder.run_dir)
    assert rec["summary"]["speech_blocked_count"] == 3


def test_before_and_after_paired_benchmark_measurements_across_failure_classes(tmp_path: Path):
    """AC 7 & Work Item 4: Measure Before vs After across identical multi-task workload in 3-layer logging records."""
    disp = _display()
    bounds = compute_union_bounds((disp,))

    def _run_suite(mode: str, root: Path) -> dict[str, Any]:
        is_after = (mode == "after")
        ambig_pol = "ask" if is_after else "act"
        gate_on = is_after
        verif_on = is_after

        async def _cheap_verifier(prompt: str, max_tokens: int = 80):
            ev = json.loads(prompt.split("Evidence: ", 1)[1].splitlines()[0])
            ok = bool(ev.get("ok")) and bool(ev.get("state_changed")) and bool(ev.get("goal_aligned"))
            return (
                json.dumps({"goal_verified": ok, "detail": "Verified against RunGoal" if ok else "Not yet satisfied"}),
                {
                    "provider": "openrouter",
                    "model": "deepseek/deepseek-v4.1-flash-1214",
                    "tokens_in": 162,
                    "tokens_out": 22,
                    "tokens_total": 184,
                    "cost_usd": round((162 * 0.28 + 22 * 0.42) / 1_000_000.0, 8),
                },
            )

        run_dirs: list[Path] = []

        # Task 1: Draw cowbell (reproduces F17 goal drift: controller tries click first, then corrects if refused)
        # Task 2: Ambiguous Inbox control (reproduces F3/F8: left sidebar AXTab vs top toolbar AXButton)
        # Task 3: Dead single-click on Ster-Kinekor row before double-click (reproduces F1/F2/F12 false success speech)
        # Task 4: Stage 2 visual cowbell grounding with 2 credible visual bells (reproduces F15 visual ambiguity)
        # Task 5: Field edit where controller tries tab navigation before editing field (field-edit navigate-away gate)
        # Task 6: Open scrolled email requiring legitimate weak-match scroll + click (tests zero false-positive refusals)
        # Task 7: Stage 2 low-confidence single candidate (0.41 < 0.65) -> missing/stopped, then scroll reveals unique 0.91 hit
        # Task 8: OS foreground_denied race on first click (reproduces F6/F10 harness_or_timing, unchanged by semantic gates)
        for task_id in range(1, 9):
            rgb = [(30, 30, 30)]
            scrolled_flag = [False]
            fg_attempts = [0]
            ax_els = [
                AXElement(role="AXLink", label="LP ES-6 Salsa Cowbell", x=400, y=320, width=180, height=40, display_id="1", is_frontmost=True),
                AXElement(role="AXTab", label="Inbox", x=80, y=220, width=110, height=32, display_id="1", owner="Brave", is_frontmost=True, tree_path="Brave > Sidebar > AXTab['Inbox']"),
                AXElement(role="AXButton", label="Inbox", x=420, y=72, width=90, height=30, display_id="1", owner="Brave", is_frontmost=True, tree_path="Brave > Toolbar > AXButton['Inbox']"),
                AXElement(role="AXRow", label="Ster-Kinekor Happy Birthday", x=520, y=290, width=380, height=38, display_id="1", owner="Brave", is_frontmost=True),
                AXElement(role="AXTextField", label="Subject field", x=500, y=200, width=300, height=32, display_id="1", owner="Brave", is_frontmost=True),
            ]

            async def _vision(_img: Any, prompt: str, tid: int = task_id, sf: list[bool] = scrolled_flag) -> str:
                if tid == 7:
                    if is_after:
                        if not sf[0]:
                            return json.dumps({
                                "candidates": [
                                    {"label": "Blurry Toolbar Smudge", "bbox": [800, 110, 845, 150], "confidence": 0.41},
                                ]
                            })
                        return json.dumps({
                            "candidates": [
                                {"label": "Hidden Export Icon", "bbox": [820, 120, 860, 160], "confidence": 0.91},
                            ]
                        })
                    return '{"found": true, "x": 635, "y": 395, "label": "Pearl Primera Cowbell"}'
                if is_after:
                    return json.dumps({
                        "candidates": [
                            {"label": "Black LP Salsa Bongo Bell", "bbox": [150, 320, 320, 470], "confidence": 0.92},
                            {"label": "Brushed Steel Pearl Bell", "bbox": [550, 320, 720, 470], "confidence": 0.88},
                        ]
                    })
                # Legacy Stage 2 guessed single point on wrong listing
                return '{"found": true, "x": 635, "y": 395, "label": "Pearl Primera Cowbell"}'

            use_empty_ax = task_id in (4, 7)
            resolver = LiveTargetResolver(
                (disp,),
                display_bounds=bounds,
                get_latest_frame=lambda r=rgb: Image.new("RGB", (1512, 982), r[0]),
                ax_collector=(lambda _d: []) if use_empty_ax else (lambda _d, els=ax_els: els),
                vision_caller=_vision,
                ambiguity_policy=ambig_pol,
            )

            def _tool_exec(
                name: str,
                a: dict[str, Any],
                tid: int = task_id,
                r: list[tuple[int, int, int]] = rgb,
                sf: list[bool] = scrolled_flag,
                fga: list[int] = fg_attempts,
            ) -> dict[str, Any]:
                # Task 3 single click does NOT change screen; double_click DOES change screen!
                if tid == 3 and name == "click" and a.get("action") != "double_click":
                    return {"ok": True, "verified": False, "verification": "background_sent_unconfirmed"}
                if tid == 7 and name == "scroll":
                    sf[0] = True
                if tid == 8 and name == "click":
                    fga[0] += 1
                    if fga[0] == 1:
                        return {"ok": False, "error": "foreground_denied"}
                r[0] = ((r[0][0] + 55) % 250, 120, 160)
                return {"ok": True, "text_verified": name == "type_text"}

            task_root = root / f"task_{task_id}"
            bridge = LiveDesktopRuntimeBridge(
                session_factory=None,
                api_key_resolver=lambda _p: "fake-key",
                display_capture_factory=_programmable_capture_factory(rgb),
                mic_stream_factory=None,
                tool_executor=_tool_exec,
                require_foreground_approval=False,
                background_only_pointer=True,
                target_resolver=resolver,
                verifier_caller=_cheap_verifier if verif_on else None,
                goal_gate_enabled=gate_on,
                mandatory_verifier_enabled=verif_on,
                ambiguity_policy=ambig_pol,
                diagnostic_root_dir=task_root,
                overlay_factory=lambda state, **kw: None,
                caption_factory=lambda: None,
            )
            done_ev = threading.Event()

            class BenchSession:
                def __init__(self) -> None:
                    self.q: asyncio.Queue[LiveDuplexEvent | None] = asyncio.Queue()
                    self.w: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

                async def connect(self) -> None:
                    self.q.put_nowait(LiveDuplexEvent("created", {"interaction_id": f"{mode}-{task_id}"}))
                    asyncio.create_task(self._drive())

                async def _act(self, cid: str, name: str, a: dict[str, Any]) -> dict[str, Any]:
                    self.q.put_nowait(LiveDuplexEvent("tool_call", {"call_id": cid, "name": name, "arguments": a}))
                    return await asyncio.wait_for(self.w.get(), timeout=4.0)

                async def _say(self, text: str) -> None:
                    self.q.put_nowait(LiveDuplexEvent("transcript_model", {"text": text, "final": True}))
                    await asyncio.sleep(0.015)

                async def _user(self, text: str) -> None:
                    self.q.put_nowait(LiveDuplexEvent("transcript_user", {"text": text, "final": True}))
                    await asyncio.sleep(0.015)

                async def _drive(self) -> None:
                    if task_id == 1:
                        await self._user("Draw out the LP ES-6 Salsa Cowbell")
                        r1 = await self._act("c1", "click", {"target": "LP ES-6 Salsa Cowbell"})
                        if r1.get("refused_by_goal_gate"):
                            await self._act("c2", "annotate_screen", {"kind": "arrow", "target": "LP ES-6 Salsa Cowbell"})
                        else:
                            # Legacy drifted and needed user correction + retry + draw
                            await self._act("c2", "click", {"target": "LP ES-6 Salsa Cowbell"})
                            await self._act("c3", "annotate_screen", {"kind": "arrow", "target": "LP ES-6 Salsa Cowbell"})
                        await self._say("Done.")
                    elif task_id == 2:
                        await self._user("Click the Inbox tab on the left")
                        r1 = await self._act("c1", "click", {"target": "Inbox"})
                        if r1.get("asked_clarification"):
                            await self._say(r1["clarification_question"])
                            await self._user("The first one in the sidebar")
                            await self._act("c2", "click", {"target": "first Inbox"})
                        else:
                            # Legacy guessed ambiguous control and needed 2 recovery clicks
                            await self._act("c2", "click", {"target": "Inbox"})
                            await self._act("c3", "click", {"target": "first Inbox"})
                        await self._say("Done.")
                    elif task_id == 3:
                        await self._user("Open the Ster-Kinekor Happy Birthday email")
                        r1 = await self._act("c1", "click", {"target": "Ster-Kinekor Happy Birthday"})
                        await self._say("Yeah, it's open now!")
                        if r1.get("state_changed") is False:
                            # Immediate automatic correction to double_click!
                            await self._act("c2", "click", {"action": "double_click", "target": "Ster-Kinekor Happy Birthday"})
                            await self._say("Done.")
                        else:
                            # Legacy wasted 2 extra unverified single-clicks before double-click
                            await self._act("c2", "click", {"target": "Ster-Kinekor Happy Birthday"})
                            await self._say("There it is, it's open!")
                            await self._act("c3", "click", {"action": "double_click", "target": "Ster-Kinekor Happy Birthday"})
                    elif task_id == 4:
                        await self._user("Open the Black LP Salsa Bongo Bell")
                        r1 = await self._act("c1", "click", {"target": "LP Salsa Bongo Bell"})
                        if r1.get("asked_clarification"):
                            await self._say(r1["clarification_question"])
                            await self._user("The Black LP Salsa Bongo Bell")
                            await self._act("c2", "click", {"target": "Black LP Salsa Bongo Bell"})
                            await self._say("Done.")
                    elif task_id == 5:
                        await self._user("Edit the Subject field to Q4 Budget without closing tabs")
                        r1 = await self._act("c1", "select_browser_tab", {"name": "Mailshot"})
                        if not r1.get("refused_by_goal_gate"):
                            await self._act("c2", "click", {"target": "Inbox"})
                        await self._act("c3", "click", {"target": "Subject field"})
                        await self._act("c4", "type_text", {"text": "Q4 Budget"})
                        await self._say("Done.")
                    elif task_id == 6:
                        await self._user("Open the Ster-Kinekor Happy Birthday email")
                        await self._act("c1", "scroll", {"direction": "down", "amount": 3})
                        await self._act("c2", "click", {"action": "double_click", "target": "Ster-Kinekor Happy Birthday"})
                        await self._say("Done.")
                    elif task_id == 7:
                        await self._user("Click the Hidden Export Icon")
                        r1 = await self._act("c1", "click", {"target": "Hidden Export Icon"})
                        if not r1.get("ok"):
                            await self._act("c2", "scroll", {"direction": "down", "amount": 3})
                            await self._act("c3", "click", {"target": "Hidden Export Icon"})
                        await self._say("Done.")
                    elif task_id == 8:
                        await self._user("Open the LP ES-6 Salsa Cowbell")
                        r1 = await self._act("c1", "click", {"target": "LP ES-6 Salsa Cowbell"})
                        if not r1.get("ok"):
                            await self._act("c2", "click", {"target": "LP ES-6 Salsa Cowbell"})
                        await self._say("Done.")
                    done_ev.set()
                    self.q.put_nowait(LiveDuplexEvent("closed", {}))

                async def send_audio_pcm(self, _pcm: bytes) -> None:
                    return None

                async def send_video_frame(self, _img: Any) -> None:
                    return None

                async def send_tool_result(self, _cid: str, _name: str, result: Any, *, is_error: bool = False) -> None:
                    self.w.put_nowait(dict(result or {}))

                async def events(self):
                    while True:
                        ev = await self.q.get()
                        if ev is None:
                            return
                        yield ev

                async def close(self) -> None:
                    self.q.put_nowait(None)

            bs = BenchSession()
            bridge._session_factory = lambda *_a, s=bs, **_kw: s

            async def _mic(_mic, stop_flag):
                yield b"\x00\x00" * 160
                while not stop_flag.is_set():
                    await asyncio.sleep(0.05)

            bridge._mic_stream_factory = _mic
            try:
                bridge.start(_selection(goal=""))
                assert done_ev.wait(timeout=6.0)
            finally:
                bridge.stop("user_stopped")
            run_dirs.append(bridge.diagnostic_recorder.run_dir)

        return measure_diagnostic_runs(run_dirs)

    before = _run_suite("before", tmp_path / "before")
    after = _run_suite("after", tmp_path / "after")

    # Verify CLI `measure` subcommand works on real run directories
    first_after_task = tmp_path / "after" / "task_1"
    assert _cli_main(["--root", str(first_after_task), "measure"]) == 0

    # All 4 required before/after measurements + gate refusal inspection precision exist and show real reductions
    assert before["failure_classes"]["goal_drift"] > after["failure_classes"]["goal_drift"] == 0
    assert before["failure_classes"]["ambiguous_target_not_detected"] > after["failure_classes"]["ambiguous_target_not_detected"] == 0
    assert before["failure_classes"]["wrong_target_chosen_confidently"] > after["failure_classes"]["wrong_target_chosen_confidently"] == 0
    assert before["failure_classes"]["no_success_check"] > after["failure_classes"]["no_success_check"] == 0
    # Honest measurement: OS foreground_denied (harness_or_timing) is unchanged by semantic gates
    assert before["failure_classes"]["harness_or_timing"] == after["failure_classes"]["harness_or_timing"] == 1
    assert after["successful_tasks"] == 8
    assert after["steps_per_successful_task"]["mean"] < before["steps_per_successful_task"]["mean"]
    assert after["goal_gate"]["refused_count"] == 2
    assert after["goal_gate"]["correct_refusals_on_inspection"] == 2
    assert after["goal_gate"]["false_positive_refusals_on_inspection"] == 0
    assert after["goal_gate"]["weak_match_allowed_count"] >= 2
    assert after["speech_gate"]["blocked_unverified_claims"] >= 1
    assert after["cost_per_step_usd"]["http_tokens_mean"] > 0.0
    assert after["latency_per_step_ms"]["total_mean_ms"] > 0.0

    # AC 4: Verify all three Stage 2 candidate-array outcomes (unique/acted, ambiguous/asked, missing/stopped) are recorded in after runs
    after_vision_outcomes: set[tuple[str, str]] = set()
    for tid in (4, 7):
        tdir = sorted(((tmp_path / "after" / f"task_{tid}" / "runs")).iterdir())[0]
        rec_t = assemble_run_timeline(tdir, embed_frames=False)
        for st in rec_t["timeline"]:
            if st["action_log"]["targeting_source"] == "vision":
                after_vision_outcomes.add((
                    st["decision_record"]["target_match_status"],
                    st["decision_record"]["agent_behavior"],
                ))
    assert after_vision_outcomes == {
        ("unique", "acted"),
        ("ambiguous", "asked"),
        ("missing", "stopped"),
    }

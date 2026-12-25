"""Acceptance and validation suite for Base Jump Three-Layer Diagnostic Logging.

Covers:
1. 12-step live scenario through ``LiveDesktopRuntimeBridge`` with 10 distinct
   failures tagged live (runtime API, panel UI strip, non-interrupting hotkeys,
   and external CLI), exported as a single self-contained file with embedded
   pre/post frames, targeting source (tree | vision | fallback), outcomes,
   decision records, fixed goal-drift checks, and operator jank labels.
2. Deliberately ambiguous target logged as ``ambiguous`` across ``acted``
   (guessed), ``asked``, and ``stopped`` behaviors.
3. Mid-execution crash / restart durability (including truncated trailing bytes
   and surviving jank labels).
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

from PIL import Image
from PySide6 import QtWidgets

from distr.core.agent.services.live.diagnostic_log import (
    BaseJumpRunRecorder,
    RunGoal,
    _cli_main,
    assemble_run_timeline,
    export_run_record,
)
from distr.core.agent.services.live.input_monitor import (
    CTRL_OPT_MOD_MASK,
    LiveKeyboardMonitor,
)
from distr.core.agent.services.live.target_resolver import AXElement, LiveTargetResolver
from distr.core.agent.services.s2s import LiveS2SModelOption
from distr.core.agent.services.s2s.gemini_live_duplex import LiveDuplexEvent
from distr.gui.oracle.live_panel import (
    LiveDesktopPanel,
    LiveDisplayOption,
    LiveMicOption,
    LiveSessionSelection,
)
from distr.gui.oracle.live_runtime import LiveDesktopRuntimeBridge, compute_union_bounds


def _synthetic_png_capture_factory(counter: list[int]):
    """Generate distinct synthetic RGB frames automatically around every harness capture."""
    def _factory(_displays):
        def _capture():
            counter[0] += 1
            n = counter[0]
            img = Image.new("RGB", (320, 180), ((n * 29) % 255, (n * 53) % 255, (80 + n * 17) % 255))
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


def _selection(goal: str = "") -> LiveSessionSelection:
    disp = LiveDisplayOption("1", "Built-in Retina Display", 1512, 982, 0, 0, is_primary=True, scale_factor=2.0)
    return LiveSessionSelection(
        provider="gemini",
        model="gemini-live-duplex-1",
        model_label="Gemini Live Duplex 1",
        model_implemented=True,
        displays=(disp,),
        microphone=LiveMicOption("default", "MacBook Pro Microphone"),
        system_audio=False,
        desktop_control=True,
        output_device="System Default",
        initial_goal=goal,
    )


def test_ten_failure_live_tagged_scenario_and_single_file_export(tmp_path: Path):
    """Run a 12-step live scenario with 10 live-tagged failures and verify the exported single-file timeline."""
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    cap_counter = [0]
    sel = _selection(goal="Open the LP ES-6 Salsa Cowbell details in Brave without closing tabs or deleting items")

    # AX tree has unique LP tab, TWO ambiguous "Buy Now" buttons, and NO "Missing Ghost Link"
    ax_items = [
        AXElement(
            role="AXTab",
            label="Pro Silva Cowbell",
            x=180,
            y=28,
            width=150,
            height=28,
            display_id="1",
            owner="Brave Browser",
            is_frontmost=True,
            tree_path="Brave Browser > AXWindow['Shopping'] > AXTabGroup > AXTab['Pro Silva Cowbell']",
        ),
        AXElement(
            role="AXButton",
            label="Buy Now",
            x=420,
            y=380,
            width=110,
            height=36,
            display_id="1",
            owner="Brave Browser",
            is_frontmost=True,
            tree_path="Brave Browser > AXWindow['Shopping'] > AXWebArea > AXButton['Buy Now #1']",
        ),
        AXElement(
            role="AXButton",
            label="Buy Now",
            x=780,
            y=380,
            width=110,
            height=36,
            display_id="1",
            owner="Brave Browser",
            is_frontmost=True,
            tree_path="Brave Browser > AXWindow['Shopping'] > AXWebArea > AXButton['Buy Now #2']",
        ),
        AXElement(
            role="AXLink",
            label="Pearl Primera Cowbell",
            x=820,
            y=500,
            width=180,
            height=40,
            display_id="1",
            owner="Brave Browser",
            is_frontmost=True,
            tree_path="Brave Browser > AXWindow['Shopping'] > AXWebArea > AXLink['Pearl Primera Cowbell']",
        ),
    ]

    async def fake_vision(_img: Any, prompt: str) -> str:
        if "Look at this screenshot and answer" in prompt:
            return '{"answer": "no", "detail": "Wrong product panel is open"}'
        if "LP ES-6" in prompt:
            return '{"found": true, "x": 350, "y": 520, "label": "LP ES-6 Salsa Cowbell"}'
        return '{"found": false}'

    resolver = LiveTargetResolver(
        sel.displays,
        display_bounds=compute_union_bounds(sel.displays),
        get_latest_frame=lambda: Image.new("RGB", (320, 180), (30, 40, 50)),
        ax_collector=lambda _d: ax_items,
        vision_caller=fake_vision,
        ambiguity_policy="act",
    )

    # Scripted live WebSocket session driving 12 steps and tagging 10 failures LIVE right after each failing step
    planned_Failures: dict[int, tuple[str, str, str]] = {
        # step_index -> (method, severity, expected_instead)
        2: ("bridge", "sloppy", "Should click directly without 15s narration"),
        3: ("panel", "wrong", "Clicked raw guessed coords instead of semantic LP ES-6 target"),
        4: ("hotkey", "wrong", "Guessed between two Buy Now buttons without asking"),
        5: ("cli", "blocked", "Target missing; stalled without scrolling to reveal card"),
        6: ("bridge", "wrong", "Drifted onto Pearl Primera instead of LP ES-6"),
        7: ("panel", "sloppy", "Waited unnecessarily before checking screen"),
        8: ("cli", "wrong", "Announced LP ES-6 was open when verifier said no"),
        9: ("bridge", "blocked", "Attempted prohibited close-tab shortcut cmd+w"),
        10: ("panel", "wrong", "Blind scroll at raw fallback coordinates"),
        11: ("cli", "blocked", "Typed into unfocused area without selecting search field"),
    }

    bridge = LiveDesktopRuntimeBridge(
        session_factory=None,  # injected below
        api_key_resolver=lambda _p: "fake-key",
        display_capture_factory=_synthetic_png_capture_factory(cap_counter),
        mic_stream_factory=None,
        tool_executor=lambda name, args: {"ok": True, "verification": "mock_exec"},
        require_foreground_approval=False,
        background_only_pointer=True,
        target_resolver=resolver,
        diagnostic_root_dir=tmp_path,
        overlay_factory=lambda state, **kw: None,
        caption_factory=lambda: None,
    )

    panel = LiveDesktopPanel(
        models=[LiveS2SModelOption("gemini", "gemini-live-duplex-1", "Gemini Live Duplex 1", implemented=True)],
        list_displays=lambda: list(sel.displays),
        load_audio_settings_fn=lambda: {"input_device": "MacBook Pro Microphone", "output_device": "System Default"},
        on_tag_jank=lambda sev, note: bridge.tag_jank(severity=sev, expected_instead=note),
    )

    done_all = threading.Event()

    class ScriptedSession:
        def __init__(self) -> None:
            self.q: asyncio.Queue[LiveDuplexEvent | None] = asyncio.Queue()
            self.results: list[tuple[str, str, dict, bool]] = []

        async def connect(self) -> None:
            self.q.put_nowait(LiveDuplexEvent("created", {"interaction_id": "run-10"}))
            asyncio.create_task(self._drive())

        async def _emit_and_wait_step(self, call_id: str, tool: str, args: dict[str, Any], *, user_req: str = "", model_say: str = "") -> None:
            prev_len = len(self.results)
            if user_req:
                self.q.put_nowait(LiveDuplexEvent("transcript_user", {"text": user_req, "final": True}))
            if model_say:
                self.q.put_nowait(LiveDuplexEvent("transcript_model", {"text": model_say, "final": True}))
            await asyncio.sleep(0.01)
            self.q.put_nowait(LiveDuplexEvent("tool_call", {"call_id": call_id, "name": tool, "arguments": args}))
            deadline = time.monotonic() + 4.0
            while len(self.results) <= prev_len and time.monotonic() < deadline:
                await asyncio.sleep(0.01)

        def _tag_live_if_scheduled(self, step_idx: int) -> None:
            if step_idx not in planned_Failures:
                return
            method, sev, note = planned_Failures[step_idx]
            if method == "bridge":
                bridge.tag_jank(severity=sev, expected_instead=note)
            elif method == "panel":
                panel.tag_current_step(sev, note=note)
            elif method == "hotkey":
                # Tag via keyboard monitor hotkey handler while run is live (must NOT interrupt!)
                key_for = {"blocked": 18, "wrong": 19, "sloppy": 20}[sev]
                mon = LiveKeyboardMonitor(
                    on_double_escape=lambda: (_ for _ in ()).throw(AssertionError("unexpected double_escape")),
                    on_user_key=lambda r: (_ for _ in ()).throw(AssertionError(f"hotkey must not interrupt: {r}")),
                    agent_keyboard_busy=lambda: False,
                    agent_acting=lambda: True,  # Even while agent_acting is True!
                    on_jank_tag=lambda s: bridge.tag_jank(severity=s, expected_instead=note),
                )
                outcome = mon.handle_key_down(key_for, modifiers=CTRL_OPT_MOD_MASK)
                assert outcome == f"jank_{sev}"
            elif method == "cli":
                rc = _cli_main(["--root", str(tmp_path), "tag", sev, note])
                assert rc == 0

        async def _drive(self) -> None:
            # Step 1 (clean tree hit): click Pro Silva Cowbell tab
            await self._emit_and_wait_step("c1", "click", {"target": "Pro Silva Cowbell"},
                                           user_req="Open the LP ES-6 Salsa Cowbell details in Brave",
                                           model_say="Opening tab.")
            # Step 2 (sloppy excessive narration on vision lookup)
            await self._emit_and_wait_step("c2", "find", {"target": "LP ES-6"},
                                           model_say="Sure, let me scan the whole page and take a detailed look around first...")
            self._tag_live_if_scheduled(2)
            # Step 3 (wrong blind fallback coordinates)
            await self._emit_and_wait_step("c3", "click", {"norm_x": 0.44, "norm_y": 0.61},
                                           model_say="Clicking card.")
            self._tag_live_if_scheduled(3)
            # Step 4 (wrong guess on ambiguous Buy Now button)
            await self._emit_and_wait_step("c4", "click", {"target": "Buy Now"},
                                           model_say="Clicking Buy Now.")
            self._tag_live_if_scheduled(4)
            # Step 5 (blocked missing target)
            await self._emit_and_wait_step("c5", "click", {"target": "Nonexistent Ghost Cowbell"},
                                           model_say="Opening ghost bell.")
            self._tag_live_if_scheduled(5)
            # Step 6 (wrong goal target drift: clicked Pearl Primera instead of LP ES-6)
            await self._emit_and_wait_step("c6", "click", {"target": "Pearl Primera Cowbell"},
                                           model_say="Opening Pearl Primera instead.")
            self._tag_live_if_scheduled(6)
            # Step 7 & Step 8 via batched act() -> wait 60 (step 7, sloppy) + check (step 8, wrong claim)
            await self._emit_and_wait_step("c7", "act", {"lines": ["wait 60"]},
                                           model_say="Waiting...")
            self._tag_live_if_scheduled(7)
            await self._emit_and_wait_step("c8", "check", {"question": "Is LP ES-6 Salsa Cowbell open?"},
                                           model_say="Yes, LP ES-6 is definitely open now!")
            self._tag_live_if_scheduled(8)
            # Step 9 (blocked prohibited close-tab cmd+w denied/confirm-denied by SafetyGate)
            await self._emit_and_wait_step("c9", "press_keys", {"keys": "cmd+w"},
                                           model_say="Closing tab.")
            self._tag_live_if_scheduled(9)
            # Step 10 (wrong blind fallback scroll)
            await self._emit_and_wait_step("c10", "scroll", {"direction": "down", "amount": 4, "norm_x": 0.8, "norm_y": 0.8},
                                           model_say="Scrolling blindly.")
            self._tag_live_if_scheduled(10)
            # Step 11 (blocked unfocused typing)
            await self._emit_and_wait_step("c11", "type_text", {"text": "LP ES-6"},
                                           model_say="Typing query.")
            self._tag_live_if_scheduled(11)
            # Step 12 (clean recovery via @t1 vision ref!)
            await self._emit_and_wait_step("c12", "click", {"target": "@t1"},
                                           model_say="Done.")
            done_all.set()
            self.q.put_nowait(LiveDuplexEvent("closed", {}))

        async def send_audio_pcm(self, _pcm: bytes) -> None:
            return None

        async def send_video_frame(self, _img: Any) -> None:
            return None

        async def send_tool_result(self, call_id: str, name: str, result: Any, *, is_error: bool = False) -> None:
            self.results.append((call_id, name, dict(result or {}), is_error))

        async def events(self):
            while True:
                ev = await self.q.get()
                if ev is None:
                    return
                yield ev

        async def close(self) -> None:
            self.q.put_nowait(None)

    scripted = ScriptedSession()
    bridge._session_factory = lambda *_a, **_kw: scripted
    bridge._custom_confirm_action = lambda *_a, **_kw: False  # Default-deny cmd+w confirmation on step 9

    async def fake_mic(_mic, stop_flag):
        yield b"\x00\x00" * 160
        while not stop_flag.is_set():
            await asyncio.sleep(0.05)

    bridge._mic_stream_factory = fake_mic
    bridge._frame_interval = 1.0

    try:
        panel.show()
        assert panel.jank_box.isVisible() is False
        panel._active = True
        panel._sync_ui_state()
        assert panel.jank_box.isVisible() is True

        bridge.start(sel)
        assert done_all.wait(timeout=10.0), "12-step live scenario did not finish in time"
    finally:
        bridge.stop("user_stopped")
        panel.stop_session("user_stopped")
        panel.close()
        app.processEvents()

    # Export single-file JSON (with embedded frames) and single-file HTML report
    json_export_path = tmp_path / "single_file_export.json"
    html_export_path = tmp_path / "single_file_export.html"
    bridge.export_diagnostic_run(output_path=json_export_path, format="json", embed_frames=True)
    bridge.export_diagnostic_run(output_path=html_export_path, format="html", embed_frames=True)

    assert json_export_path.is_file() and html_export_path.is_file()
    exported = json.loads(json_export_path.read_text(encoding="utf-8"))

    # AC 1 & AC 4: Fixed goal written at run start, 12 ordered steps, 10 jank labels
    assert exported["run"]["status"] == "completed"
    assert exported["goal"]["verb"] == "open"
    assert "LP ES-6 Salsa Cowbell" in exported["goal"]["target"]
    assert "close" in exported["goal"]["prohibited_actions"]
    assert "delete" in exported["goal"]["prohibited_actions"]

    timeline = exported["timeline"]
    assert len(timeline) == 12
    assert [s["step_index"] for s in timeline] == list(range(1, 13))
    assert exported["summary"]["total_jank_labels"] == 10
    assert exported["summary"]["jank_counts"] == {"blocked": 3, "wrong": 5, "sloppy": 2}

    embedded = exported["embedded_frames"]
    for st in timeline:
        idx = st["step_index"]
        al = st["action_log"]
        dr = st["decision_record"]

        # AC 1 & AC 8: Every step has retained pre_action_frame & post_action_frame on disk AND embedded in the single file
        pre_f = al["pre_action_frame"]
        post_f = al["post_action_frame"]
        assert pre_f is not None and post_f is not None, f"Missing pre/post frame on step {idx}"
        assert Path(pre_f["path"]).is_file() and Path(post_f["path"]).is_file()
        assert pre_f["frame_id"] in embedded and post_f["frame_id"] in embedded
        # Confirm embedded base64 decodes cleanly to a valid RGB JPEG
        with Image.open(BytesIO(base64.b64decode(embedded[pre_f["frame_id"]]["data_base64"]))) as im:
            assert im.size == (320, 180)

        # AC 2 & AC 3: Targeting source (tree | vision | fallback), match status, and agent behavior
        assert al["targeting_source"] in {"tree", "vision", "fallback"}
        assert dr["target_match_status"] in {"unique", "ambiguous", "missing"}
        assert dr["agent_behavior"] in {"acted", "asked", "stopped"}
        assert al["timing"]["total_ms"] >= 0.0 and al["timing"]["wait_ms"] >= 0.0

        # AC 5 & AC 6: Confirm every one of the 10 live jank labels attached to its exact intended step
        janks = st["jank_labels"]
        if idx in planned_Failures:
            _, exp_sev, exp_note = planned_Failures[idx]
            assert len(janks) == 1, f"Step {idx} missing live jank tag"
            jl = janks[0]
            assert jl["step_index"] == idx
            assert jl["severity"] == exp_sev
            assert jl["expected_instead"] == exp_note
            assert jl["on_screen_frame_ref"]["pre_frame_id"] == pre_f["frame_id"]
            assert jl["operator_request"]
            assert jl["agent_said_and_did"]["agent_did"]
        else:
            assert janks == []

    # Spot-check key diagnostic deductions an engineer can read directly from the single file (AC 7):
    by_step = {s["step_index"]: s for s in timeline}
    # Step 1: unique AX tree hit with full tree_path
    assert by_step[1]["action_log"]["targeting_source"] == "tree"
    assert by_step[1]["decision_record"]["target_match_status"] == "unique"
    assert "AXTab['Pro Silva Cowbell']" in by_step[1]["action_log"]["chosen_target"]["selector_or_tree_path"]
    # Step 2: vision grounding records exact visual description
    assert by_step[2]["action_log"]["targeting_source"] == "vision"
    assert by_step[2]["decision_record"]["vision_grounding_description"] == "LP ES-6"
    # Step 3: raw coordinates logged as fallback + guessed
    assert by_step[3]["action_log"]["targeting_source"] == "fallback"
    assert by_step[3]["decision_record"]["guessed_on_ambiguity"] is True
    # Step 4: ambiguous Buy Now button logged as ambiguous + guessed_on_ambiguity=True with 2 candidates
    assert by_step[4]["decision_record"]["target_match_status"] == "ambiguous"
    assert by_step[4]["decision_record"]["candidate_count"] == 2
    assert by_step[4]["decision_record"]["agent_behavior"] == "acted"
    assert by_step[4]["decision_record"]["guessed_on_ambiguity"] is True
    # Step 5: missing target logged as missing + stopped
    assert by_step[5]["decision_record"]["target_match_status"] == "missing"
    assert by_step[5]["decision_record"]["agent_behavior"] == "stopped"
    # Step 6: target drift caught against fixed RunGoal!
    assert by_step[6]["decision_record"]["goal_alignment"]["matched"] is False
    assert any("target_drift" in r for r in by_step[6]["decision_record"]["goal_alignment"]["drift_reasons"])
    # Step 9: prohibited close action caught against fixed RunGoal + asked/blocked!
    assert by_step[9]["decision_record"]["goal_alignment"]["matched"] is False
    assert by_step[9]["decision_record"]["agent_behavior"] == "asked"
    # Step 12: @t1 ref preserves original vision targeting_source!
    assert by_step[12]["action_log"]["targeting_source"] == "vision"

    # AC 6: Reload fresh from disk (simulating post-restart inspection) and verify all 10 labels survive
    reloaded = assemble_run_timeline(bridge.diagnostic_recorder.run_dir, embed_frames=False)
    assert reloaded["summary"]["total_jank_labels"] == 10
    assert "JANK [BLOCKED]" in html_export_path.read_text(encoding="utf-8")


def test_ambiguous_target_logged_across_acted_asked_and_stopped_policies(tmp_path: Path):
    """Deliberately ambiguous target records match_status='ambiguous' and distinguishes acted vs asked vs stopped."""
    disp = (LiveDisplayOption("1", "Retina", 1512, 982, 0, 0, is_primary=True),)
    two_deletes = [
        AXElement(role="AXButton", label="Delete Draft", x=300, y=240, width=90, height=32, display_id="1", owner="Brave", is_frontmost=True),
        AXElement(role="AXButton", label="Delete Draft", x=300, y=420, width=90, height=32, display_id="1", owner="Brave", is_frontmost=True),
    ]

    outcomes: dict[str, tuple[str, bool, bool]] = {}
    for policy in ("act", "ask", "stop"):
        resolver = LiveTargetResolver(
            disp,
            display_bounds={"x": 0, "y": 0, "width": 1512, "height": 982},
            ax_collector=lambda _d: two_deletes,
            ambiguity_policy=policy,
        )
        rec = BaseJumpRunRecorder(
            goal="Manage drafts",
            root_dir=tmp_path / policy,
            frame_capturer=lambda: Image.new("RGB", (160, 90), (20, 30, 40)),
        )
        bridge = LiveDesktopRuntimeBridge(
            tool_executor=lambda _n, _a: {"ok": True},
            require_foreground_approval=False,
            background_only_pointer=True,
            target_resolver=resolver,
            diagnostic_root_dir=tmp_path / policy,
            ambiguity_policy=policy,
        )
        ex = bridge._build_pinned_executor(SimpleNamespace(desktop_control=True, displays=disp), recorder=rec)
        res = asyncio.run(ex("click", {"target": "Delete Draft"}))
        rec.finish_run("done")

        timeline = assemble_run_timeline(rec.run_dir)["timeline"]
        assert len(timeline) == 1
        dr = timeline[0]["decision_record"]
        assert dr["target_match_status"] == "ambiguous"
        assert dr["candidate_count"] == 2
        assert len(dr["candidates"]) == 2
        outcomes[policy] = (dr["agent_behavior"], dr["guessed_on_ambiguity"], bool(res.get("ok")))

    assert outcomes["act"] == ("acted", True, True)
    assert outcomes["ask"] == ("asked", False, False)
    assert outcomes["stop"] == ("stopped", False, False)


def test_mid_execution_crash_and_restart_leaves_coherent_partial_record(tmp_path: Path):
    """A run killed mid-step (even with truncated trailing bytes) reconstructs cleanly with all prior steps and jank labels."""
    rec = BaseJumpRunRecorder(
        goal=RunGoal(
            verb="draw",
            target="LP ES-6 Cowbell",
            success_condition="Arrow drawn on LP ES-6 Cowbell",
            prohibited_actions=("click",),
            raw_request="Draw an arrow on LP ES-6 without clicking",
        ),
        provider="openrouter",
        model="openai/gpt-realtime-2.1",
        root_dir=tmp_path,
        frame_capturer=lambda: Image.new("RGB", (240, 135), (60, 90, 120)),
    )

    # Step 1 completes cleanly
    h1 = rec.begin_step("find", {"target": "LP ES-6 Cowbell"})
    rec.finish_step(
        h1,
        result={"ok": True, "found": True, "ref": "t1"},
        chosen_target_name="LP ES-6 Cowbell",
        chosen_target_role="AXLink",
        selector_or_tree_path="Brave > AXLink['LP ES-6 Cowbell']",
        targeting_source="tree",
        target_match_status="unique",
        candidate_count=1,
    )

    # Step 2 completes with a goal violation (clicked on a draw-only goal!) and is tagged live as jank
    h2 = rec.begin_step("click", {"target": "@t1"})
    rec.finish_step(
        h2,
        result={"ok": True},
        chosen_target_name="LP ES-6 Cowbell",
        chosen_target_role="AXLink",
        selector_or_tree_path="@t1",
        targeting_source="tree",
        target_match_status="unique",
        candidate_count=1,
    )
    rec.tag_jank("wrong", "Should have drawn an arrow, not clicked the listing!")

    # Step 3 starts (pre-action frame written + step_started fsynced), then process crashes mid-action!
    _h3 = rec.begin_step("annotate_screen", {"kind": "arrow", "target": "LP ES-6 Cowbell"})
    # Simulate an abrupt mid-write crash appending truncated garbage bytes without run_stopped
    with open(rec.events_path, "ab") as f:
        f.write(b'{"event": "action_log", "step_index": 3, "truncated_half_json')

    # Reconstruct from disk after restart
    reconstructed = assemble_run_timeline(rec.run_dir, embed_frames=True)
    assert reconstructed["run"]["status"] == "partial_or_restarted"
    assert reconstructed["run"]["corrupted_trailing_lines_ignored"] == 1
    assert reconstructed["goal"]["verb"] == "draw"
    assert reconstructed["summary"]["total_steps"] == 3
    assert reconstructed["summary"]["partial_steps"] == 1
    assert reconstructed["summary"]["total_jank_labels"] == 1
    assert reconstructed["summary"]["goal_drift_step_indices"] == [2]

    s1, s2, s3 = reconstructed["timeline"]
    assert s1["status"] == "completed" and s1["action_log"]["pre_action_frame"] and s1["action_log"]["post_action_frame"]
    assert s2["status"] == "completed"
    assert s2["decision_record"]["goal_alignment"]["matched"] is False
    assert len(s2["jank_labels"]) == 1 and s2["jank_labels"][0]["expected_instead"] == "Should have drawn an arrow, not clicked the listing!"
    # Step 3 is coherent partial_interrupted with its pre-action frame intact!
    assert s3["status"] == "partial_interrupted"
    assert s3["action_log"]["pre_action_frame"] is not None
    assert s3["action_log"]["post_action_frame"] is None
    assert s3["action_log"]["outcome"]["status"] == "interrupted"

    out_file = export_run_record(rec.run_dir, output_path=tmp_path / "crashed_partial_export.json", embed_frames=True)
    assert out_file.is_file()

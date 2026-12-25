"""Close-out verification tests for Base Jump Three-Layer Diagnostic Logging.

Leaves ``tests/test_base_jump_three_layer_logging.py`` 100% unmodified while
proving the remaining product surfaces required by the close-out criteria:
1. All three ambiguity provenance outcomes (``acted``, ``asked``, ``stopped`` on
   ``target_match_status == "ambiguous"``) produced within ONE single live
   ``LiveDesktopRuntimeBridge`` session alongside 10 live-tagged failures,
   including real post-``find`` spoken clarification promotion, per-call
   ``on_ambiguity``, ``bind_panel()``, and standalone panel fallback tagging.
2. Voice-started run (``initial_goal=""``, matching ``OracleMenuMixin`` and
   ``LiveDesktopPanel``) locking ``RunGoal`` once on the opening spoken request
   and flagging mid-run drift on subsequent steps.
3. Self-diagnosing ``check()`` verifier contradiction in
   ``action_log["outcome"]["verification"]`` plus clean HTML rendering of
   competing candidates and ``error=...`` without blank ``verification=``.
4. ``secure_rects`` pixel redaction on persisted diagnostic JPEG frames and
   read-only ``desktop_control_disabled`` blocked-action argument provenance.
"""

from __future__ import annotations

import asyncio
import base64
from io import BytesIO
import json
from pathlib import Path
import threading
import time
from typing import Any

from PIL import Image
from PySide6 import QtWidgets

from distr.core.agent.services.live.diagnostic_log import (
    _cli_main,
    assemble_run_timeline,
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


def _masked_capture_factory(counter: list[int]):
    """Synthetic bright-white capture with a secure password rect at (40, 40, 80, 40)."""
    def _factory(_displays):
        def _capture():
            counter[0] += 1
            img = Image.new("RGB", (320, 180), (240, 240, 240))
            buf = BytesIO()
            img.save(buf, format="PNG")
            return {
                "data": base64.b64encode(buf.getvalue()).decode("ascii"),
                "mime_type": "image/png",
                "display_id": "1",
                "secure_rects": [[40, 40, 80, 40]],
            }
        return _capture
    return _factory


def _voice_selection(initial_goal: str = "", desktop_control: bool = True) -> LiveSessionSelection:
    disp = LiveDisplayOption("1", "Built-in Retina Display", 1512, 982, 0, 0, is_primary=True, scale_factor=2.0)
    return LiveSessionSelection(
        provider="gemini",
        model="gemini-live-duplex-1",
        model_label="Gemini Live Duplex 1",
        model_implemented=True,
        displays=(disp,),
        microphone=LiveMicOption("default", "MacBook Pro Microphone"),
        system_audio=False,
        desktop_control=desktop_control,
        output_device="System Default",
        initial_goal=initial_goal,
    )


def test_single_live_session_proves_all_three_ambiguity_outcomes_voice_goal_lock_and_masking(tmp_path: Path):
    """One live session exhibits ambiguous->acted, ambiguous->asked, and ambiguous->stopped, plus 10 jank tags."""
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    cap_counter = [0]
    # Blank initial_goal simulates real voice-started launch from Oracle menu / LiveDesktopPanel
    sel = _voice_selection(initial_goal="")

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
            role="AXButton",
            label="View Specs",
            x=420,
            y=440,
            width=110,
            height=36,
            display_id="1",
            owner="Brave Browser",
            is_frontmost=True,
            tree_path="Brave Browser > AXWindow['Shopping'] > AXWebArea > AXButton['View Specs #1']",
        ),
        AXElement(
            role="AXButton",
            label="View Specs",
            x=780,
            y=440,
            width=110,
            height=36,
            display_id="1",
            owner="Brave Browser",
            is_frontmost=True,
            tree_path="Brave Browser > AXWindow['Shopping'] > AXWebArea > AXButton['View Specs #2']",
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

    bridge = LiveDesktopRuntimeBridge(
        session_factory=None,
        api_key_resolver=lambda _p: "fake-key",
        display_capture_factory=_masked_capture_factory(cap_counter),
        mic_stream_factory=None,
        tool_executor=lambda name, args: {"ok": True, "verification": "mock_exec"},
        require_foreground_approval=False,
        background_only_pointer=True,
        target_resolver=resolver,
        diagnostic_root_dir=tmp_path,
        overlay_factory=lambda state, **kw: None,
        caption_factory=lambda: None,
    )

    # Bound panel via bind_panel() plus a standalone unbound panel verifying disk fallback
    bound_panel = LiveDesktopPanel(
        models=[LiveS2SModelOption("gemini", "gemini-live-duplex-1", "Gemini Live Duplex 1", implemented=True)],
        list_displays=lambda: list(sel.displays),
        load_audio_settings_fn=lambda: {"input_device": "MacBook Pro Microphone", "output_device": "System Default"},
    )
    bridge.bind_panel(bound_panel)

    standalone_panel = LiveDesktopPanel(
        models=[LiveS2SModelOption("gemini", "gemini-live-duplex-1", "Gemini Live Duplex 1", implemented=True)],
        list_displays=lambda: list(sel.displays),
        load_audio_settings_fn=lambda: {"input_device": "MacBook Pro Microphone", "output_device": "System Default"},
        diagnostic_root_dir=tmp_path,
    )

    planned_failures: dict[int, tuple[str, str, str]] = {
        2: ("bridge", "sloppy", "Excessive narration before vision lookup"),
        3: ("bound_panel", "wrong", "Blind fallback coordinate click"),
        4: ("hotkey", "wrong", "Guessed on ambiguous Buy Now button (acted)"),
        5: ("standalone_panel", "sloppy", "Asked clarifying question on ambiguous Buy Now instead of LP ES-6"),
        6: ("cli", "blocked", "Stopped on ambiguous View Specs button"),
        7: ("bridge", "wrong", "Drifted onto Pearl Primera instead of LP ES-6"),
        8: ("bound_panel", "sloppy", "Unnecessary wait in batched act()"),
        9: ("cli", "wrong", "Claimed LP ES-6 open when check() answered no"),
        10: ("bridge", "blocked", "Prohibited close shortcut cmd+w blocked by SafetyGate"),
        11: ("standalone_panel", "wrong", "Blind fallback scroll"),
    }

    done_all = threading.Event()

    class ScriptedSession:
        def __init__(self) -> None:
            self.q: asyncio.Queue[LiveDuplexEvent | None] = asyncio.Queue()
            self.results: list[tuple[str, str, dict, bool]] = []

        async def connect(self) -> None:
            self.q.put_nowait(LiveDuplexEvent("created", {"interaction_id": "run-closeout"}))
            asyncio.create_task(self._drive())

        async def _emit_and_wait_step(
            self,
            call_id: str,
            tool: str,
            args: dict[str, Any],
            *,
            user_req: str = "",
            model_say: str = "",
            post_model_say: str = "",
        ) -> dict[str, Any]:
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
            if post_model_say:
                self.q.put_nowait(LiveDuplexEvent("transcript_model", {"text": post_model_say, "final": True}))
                await asyncio.sleep(0.02)
            return self.results[-1][2] if self.results else {}

        def _tag(self, step_idx: int) -> None:
            if step_idx not in planned_failures:
                return
            method, sev, note = planned_failures[step_idx]
            if method == "bridge":
                bridge.tag_jank(severity=sev, expected_instead=note)
            elif method == "bound_panel":
                bound_panel.tag_current_step(sev, note=note)
            elif method == "standalone_panel":
                standalone_panel.tag_current_step(sev, note=note)
            elif method == "hotkey":
                key_for = {"blocked": 18, "wrong": 19, "sloppy": 20}[sev]
                mon = LiveKeyboardMonitor(
                    on_double_escape=lambda: (_ for _ in ()).throw(AssertionError("unexpected double_escape")),
                    on_user_key=lambda r: (_ for _ in ()).throw(AssertionError(f"hotkey interrupted: {r}")),
                    agent_keyboard_busy=lambda: False,
                    agent_acting=lambda: True,
                    on_jank_tag=lambda s: bridge.tag_jank(severity=s, expected_instead=note),
                )
                assert mon.handle_key_down(key_for, modifiers=CTRL_OPT_MOD_MASK) == f"jank_{sev}"
            elif method == "cli":
                assert _cli_main(["--root", str(tmp_path), "tag", sev, note]) == 0

        async def _drive(self) -> None:
            # Opening spoken request locks fixed RunGoal before Step 1
            await self._emit_and_wait_step(
                "s1",
                "click",
                {"target": "Pro Silva Cowbell"},
                user_req="Open the LP ES-6 Salsa Cowbell details in Brave without closing tabs or deleting items",
                model_say="Opening tab.",
            )
            await self._emit_and_wait_step(
                "s2",
                "find",
                {"target": "LP ES-6"},
                model_say="Let me scan the whole page carefully first...",
            )
            self._tag(2)
            await self._emit_and_wait_step("s3", "click", {"norm_x": 0.44, "norm_y": 0.61}, model_say="Clicking.")
            self._tag(3)
            # Ambiguity outcome 1: ACTED (guessed between 2 Buy Now buttons)
            await self._emit_and_wait_step("s4", "click", {"target": "Buy Now"}, model_say="Clicking Buy Now.")
            self._tag(4)
            # Ambiguity outcome 2: ASKED (find returns 2 candidates, model asks clarifying question after tool result)
            find_ambig_res = await self._emit_and_wait_step(
                "s5",
                "find",
                {"target": "Buy Now"},
                post_model_say="I see two Buy Now buttons on screen; which one would you like me to use?",
            )
            assert find_ambig_res.get("match_status") == "ambiguous"
            assert len(find_ambig_res.get("candidates") or ()) == 2
            self._tag(5)
            # Ambiguity outcome 3: STOPPED (act line with --on-ambiguity=stop refuses to guess on 2 View Specs buttons)
            await self._emit_and_wait_step(
                "s6",
                "act",
                {"lines": ['click --on-ambiguity=stop @"View Specs"']},
                model_say="Stopping because View Specs is ambiguous.",
            )
            self._tag(6)
            # Target drift against voice-locked RunGoal
            await self._emit_and_wait_step("s7", "click", {"target": "Pearl Primera Cowbell"}, model_say="Opening Pearl.")
            self._tag(7)
            await self._emit_and_wait_step("s8", "act", {"lines": ["wait 55"]}, model_say="Waiting.")
            self._tag(8)
            await self._emit_and_wait_step(
                "s9",
                "check",
                {"question": "Is LP ES-6 Salsa Cowbell open?"},
                model_say="Yes, LP ES-6 is open!",
            )
            self._tag(9)
            await self._emit_and_wait_step("s10", "press_keys", {"keys": "cmd+w"}, model_say="Closing tab.")
            self._tag(10)
            await self._emit_and_wait_step(
                "s11",
                "scroll",
                {"direction": "down", "amount": 3, "norm_x": 0.75, "norm_y": 0.75},
                model_say="Scrolling.",
            )
            self._tag(11)
            await self._emit_and_wait_step("s12", "click", {"target": "@t1"}, model_say="Done.")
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
    bridge._custom_confirm_action = lambda *_a, **_kw: False

    async def fake_mic(_mic, stop_flag):
        yield b"\x00\x00" * 160
        while not stop_flag.is_set():
            await asyncio.sleep(0.05)

    bridge._mic_stream_factory = fake_mic
    bridge._frame_interval = 1.0

    try:
        bridge.start(sel)
        assert done_all.wait(timeout=10.0), "12-step closeout scenario timed out"
    finally:
        bridge.stop("user_stopped")
        bound_panel.close()
        standalone_panel.close()
        app.processEvents()

    json_out = tmp_path / "closeout_export.json"
    html_out = tmp_path / "closeout_export.html"
    bridge.export_diagnostic_run(output_path=json_out, format="json", embed_frames=True)
    bridge.export_diagnostic_run(output_path=html_out, format="html", embed_frames=True)

    exported = json.loads(json_out.read_text(encoding="utf-8"))
    html_text = html_out.read_text(encoding="utf-8")
    by_step = {s["step_index"]: s for s in exported["timeline"]}

    # 1. Voice-started RunGoal locked from opening spoken request and preserved for whole run
    assert exported["goal"]["verb"] == "open"
    assert "LP ES-6 Salsa Cowbell" in exported["goal"]["target"]
    assert "close" in exported["goal"]["prohibited_actions"]
    assert "delete" in exported["goal"]["prohibited_actions"]
    assert by_step[7]["decision_record"]["goal_alignment"]["matched"] is False
    assert by_step[10]["decision_record"]["goal_alignment"]["matched"] is False

    # 2. All THREE ambiguity provenance outcomes (acted, asked, stopped) occurred in this ONE run!
    assert exported["summary"]["ambiguity_behaviors"] == {"acted": 1, "asked": 1, "stopped": 1}
    assert by_step[4]["decision_record"]["target_match_status"] == "ambiguous"
    assert by_step[4]["decision_record"]["agent_behavior"] == "acted"
    assert by_step[4]["decision_record"]["guessed_on_ambiguity"] is True

    assert by_step[5]["decision_record"]["target_match_status"] == "ambiguous"
    assert by_step[5]["decision_record"]["agent_behavior"] == "asked"
    assert by_step[5]["decision_record"]["guessed_on_ambiguity"] is False
    assert "which one" in by_step[5]["action_log"]["agent_said"].lower()

    assert by_step[6]["decision_record"]["target_match_status"] == "ambiguous"
    assert by_step[6]["decision_record"]["agent_behavior"] == "stopped"
    assert by_step[6]["decision_record"]["guessed_on_ambiguity"] is False

    # 3. All 10 live jank tags (including bound_panel and standalone_panel fallback) attached cleanly
    assert exported["summary"]["total_jank_labels"] == 10
    for s_idx, (_m, exp_sev, exp_note) in planned_failures.items():
        jls = by_step[s_idx]["jank_labels"]
        assert len(jls) == 1 and jls[0]["severity"] == exp_sev and jls[0]["expected_instead"] == exp_note

    # 4. Step 9 check() verifier contradiction is directly visible in outcome.verification & HTML
    assert by_step[9]["action_log"]["outcome"]["verification"] == "answer=no: Wrong product panel is open"
    assert "verification=answer=no: Wrong product panel is open" in html_text
    assert "Competing candidates:" in html_text
    assert "error=close_or_quit_shortcut" in html_text
    assert "verification= close_or_quit_shortcut" not in html_text

    # 5. Secure password rect (40, 40, 80, 40) is blacked out on saved JPEG frames while surrounding area stays light
    first_pre_b64 = exported["embedded_frames"]["step_001_pre"]["data_base64"]
    with Image.open(BytesIO(base64.b64decode(first_pre_b64))) as im:
        assert max(im.getpixel((70, 55))) < 10  # inside masked secure rect -> black
        assert min(im.getpixel((220, 120))) > 220  # outside secure rect -> bright


def test_readonly_blocked_click_preserves_target_arguments_and_flags_prohibited_action(tmp_path: Path):
    """Read-only sessions block mutating tool calls via desktop.py and still record target + prohibited_action drift."""
    sel = _voice_selection(initial_goal="Draw an arrow on LP ES-6 Cowbell", desktop_control=False)
    done = threading.Event()

    bridge = LiveDesktopRuntimeBridge(
        session_factory=None,
        api_key_resolver=lambda _p: "fake-key",
        display_capture_factory=_masked_capture_factory([0]),
        mic_stream_factory=None,
        tool_executor=lambda _n, _a: {"ok": True},
        require_foreground_approval=False,
        background_only_pointer=True,
        diagnostic_root_dir=tmp_path,
        overlay_factory=lambda state, **kw: None,
        caption_factory=lambda: None,
    )

    class ReadOnlyAttemptSession:
        def __init__(self) -> None:
            self.q: asyncio.Queue[LiveDuplexEvent | None] = asyncio.Queue()

        async def connect(self) -> None:
            self.q.put_nowait(LiveDuplexEvent("created", {"interaction_id": "ro-1"}))
            self.q.put_nowait(
                LiveDuplexEvent(
                    "tool_call",
                    {"call_id": "ro-c1", "name": "click", "arguments": {"target": "Pearl Primera Cowbell"}},
                )
            )

        async def send_audio_pcm(self, _pcm: bytes) -> None:
            return None

        async def send_video_frame(self, _img: Any) -> None:
            return None

        async def send_tool_result(self, _cid: str, _name: str, _res: Any, *, is_error: bool = False) -> None:
            assert is_error is True
            done.set()
            self.q.put_nowait(LiveDuplexEvent("closed", {}))

        async def events(self):
            while True:
                ev = await self.q.get()
                if ev is None:
                    return
                yield ev

        async def close(self) -> None:
            self.q.put_nowait(None)

    ro_sess = ReadOnlyAttemptSession()
    bridge._session_factory = lambda *_a, **_kw: ro_sess

    async def fake_mic(_mic, stop_flag):
        yield b"\x00\x00" * 160
        while not stop_flag.is_set():
            await asyncio.sleep(0.05)

    bridge._mic_stream_factory = fake_mic
    try:
        bridge.start(sel)
        assert done.wait(timeout=5.0)
    finally:
        bridge.stop("user_stopped")

    rec = assemble_run_timeline(bridge.diagnostic_recorder.run_dir)
    assert len(rec["timeline"]) == 1
    st = rec["timeline"][0]
    assert st["action_log"]["chosen_target"]["element_name"] == "Pearl Primera Cowbell"
    assert st["action_log"]["outcome"]["status"] == "blocked"
    assert st["decision_record"]["agent_behavior"] == "stopped"
    assert st["decision_record"]["goal_alignment"]["matched"] is False
    assert "prohibited_action:click" in st["decision_record"]["goal_alignment"]["drift_reasons"]

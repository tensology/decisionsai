"""Regression tests reproducing the live 'Compose + write hello my name is alex' shutdown bugs (2026-12-21):

1. Unknown function_result call_id crash:
   In turn-scoped open_on_speech mode, a tool call lasting >0.4s triggered slow_tool_wait closing Socket #1;
   mic speech_onset during tool execution opened Socket #2; when the tool finished, cur_session was Socket #2
   (not None), so run_live_desktop sent Socket #1's call_id as function_result onto Socket #2, causing Gemini
   to emit {'message': 'Unknown function_result call_id.', 'code': 'invalid_request'} and shutting down Live.
2. Multi-step Live bridge continuity:
   LiveDesktopRuntimeBridge must keep the turn socket open across multi-step tool chains
   (Step 1: click Compose -> fresh post-action video frame + function_result on same socket -> Step 2: type_text)
   instead of killing the store:false interaction after 0.40s.
3. Initial screen frame before speech audio:
   On speech_onset socket wake, Frame #1 must be sent on the wire BEFORE user speech audio chunks so Gemini
   never claims the screen is unshared ("If you share your screen again, I'll open it.").
4. Exact Run 1 AX false ambiguity ("Compose button in Gmail"):
   rank_ax_elements must uniquely select AXWebArea > AXButton['Compose'] rather than tying at score 2.1 with
   two Brave AXTabGroup > AXRadioButton['Inbox - ... - Gmail - Memory usage - 344 MB'] browser tabs.
"""

from __future__ import annotations

import asyncio
import base64
from io import BytesIO
import json
import math
import os
import struct
import threading
import time
from typing import Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
import pytest
from PySide6 import QtWidgets

from distr.core.agent.services.live.target_resolver import AXElement, rank_ax_elements
from distr.core.agent.services.s2s.desktop import LiveSocketMetricsTracker, run_live_desktop
from distr.core.agent.services.s2s.gemini_live_duplex import LiveDuplexEvent, parse_wire_event
from distr.gui.oracle.live_panel import LiveDisplayOption, LiveMicOption, LiveSessionSelection
from distr.gui.oracle.live_runtime import LiveDesktopRuntimeBridge


def _speech_pcm_100ms(amp: int = 2100) -> bytes:
    samples = [int(amp * math.sin(2.0 * math.pi * 440.0 * (i / 16000.0))) for i in range(1600)]
    return struct.pack(f"<{len(samples)}h", *samples)


def test_run1_compose_button_in_gmail_does_not_tie_with_gmail_browser_tabs():
    """Exact reproduction of Run 20261221-151746-ec419362 decision_record candidates."""
    elements = [
        AXElement(
            role="AXRadioButton",
            label="Inbox - alex@example.com - Gmail - Pinned - Memory usage - 344 MB",
            x=141,
            y=50,
            width=38,
            height=40,
            display_id="3",
            owner="Brave Browser",
            is_frontmost=False,
            tree_path="Brave Browser > AXWindow['Inbox - alex@example.com - Gmai'] > AXTabGroup > AXRadioButton['Inbox - alex@example.com - Gmail - Pinn']",
        ),
        AXElement(
            role="AXRadioButton",
            label="Inbox - alex@example.com - Gmail - Memory usage - 347 MB",
            x=986,
            y=50,
            width=248,
            height=40,
            display_id="3",
            owner="Brave Browser",
            is_frontmost=False,
            tree_path="Brave Browser > AXWindow['Inbox - alex@example.com - Gmai'] > AXTabGroup > AXRadioButton['Inbox - alex@example.com - Gmail - Memo']",
        ),
        AXElement(
            role="AXButton",
            label="Compose",
            x=79,
            y=245,
            width=143,
            height=56,
            display_id="3",
            owner="Brave Browser",
            is_frontmost=False,
            tree_path="Brave Browser > AXWindow['Inbox - alex@example.com - Gmai'] > AXScrollArea > AXWebArea > AXButton['Compose']",
        ),
    ]

    picked, status, candidates = rank_ax_elements(elements, "Compose button in Gmail")
    assert status == "unique", f"Expected unique Compose button, got {status}: {candidates}"
    assert picked is not None
    assert picked[0].label == "Compose"
    assert picked[0].role == "AXButton"


def test_turn_scoped_speech_onset_primes_video_frame_before_audio_and_never_leaks_stale_call_id():
    """Reproduces both Frame-after-speech race and Socket #1 call_id sent to Socket #2 crash."""

    async def _scenario() -> None:
        stop_ev = asyncio.Event()
        metrics = LiveSocketMetricsTracker()
        events_seen: list[LiveDuplexEvent] = []
        sockets: list[StrictGeminiSocket] = []

        class StrictGeminiSocket:
            def __init__(self, idx: int) -> None:
                self.idx = idx
                self._ws = object()  # marks real WebSocket wire contract
                self._closed = False
                self.issued_call_ids: set[str] = set()
                self.wire_order: list[str] = []
                self.text_inputs: list[str] = []
                self.q: asyncio.Queue[LiveDuplexEvent | None] = asyncio.Queue()

            async def connect(self) -> None:
                self.q.put_nowait(LiveDuplexEvent("created", {"interaction_id": f"gem-int-{self.idx}"}))

            async def send_video_frame(self, _img: Any, *, force: bool = False) -> bool:
                self.wire_order.append("video")
                return True

            async def send_audio_pcm(self, _pcm: bytes) -> None:
                self.wire_order.append("audio")
                if self.idx == 1 and not self.issued_call_ids and self.wire_order.count("audio") == 2:
                    cid = "call_sock1_compose"
                    self.issued_call_ids.add(cid)
                    self.q.put_nowait(LiveDuplexEvent("transcript_user", {"text": "Open compose and write hello", "final": True}))
                    self.q.put_nowait(
                        LiveDuplexEvent("tool_call", {"call_id": cid, "name": "click", "arguments": {"norm_x": 0.2, "norm_y": 0.3}})
                    )

            async def send_tool_result(self, call_id: str, name: str, result: Any, *, is_error: bool = False) -> None:
                self.wire_order.append(f"function_result:{call_id}")
                if call_id not in self.issued_call_ids:
                    # Exact Google Gemini Live v1beta rejection seen in launcher.log at 15:18:09 and 15:19:04!
                    self.q.put_nowait(
                        LiveDuplexEvent("error", {"message": "Unknown function_result call_id.", "code": "invalid_request"})
                    )
                    return
                self.q.put_nowait(LiveDuplexEvent("transcript_model", {"text": "Done.", "final": True}))
                self.q.put_nowait(LiveDuplexEvent("turn_complete", {}))

            async def send_text_input(self, text: str) -> None:
                self.wire_order.append("text_input")
                self.text_inputs.append(text)
                self.q.put_nowait(LiveDuplexEvent("transcript_model", {"text": "Resumed.", "final": True}))
                self.q.put_nowait(LiveDuplexEvent("turn_complete", {}))

            async def events(self):
                while not self._closed:
                    ev = await self.q.get()
                    if ev is None:
                        return
                    yield ev

            async def close(self) -> None:
                self._closed = True
                self.q.put_nowait(None)

        def make_sock() -> StrictGeminiSocket:
            s = StrictGeminiSocket(len(sockets) + 1)
            sockets.append(s)
            return s

        async def slow_click(_name: str, _args: Any) -> dict[str, Any]:
            # Tool takes 0.35s while suspend_socket_on_slow_tool_s=0.08s and mic keeps picking up speech!
            await asyncio.sleep(0.35)
            return {"ok": True, "state_changed": True, "goal_verified": False}

        async def continuous_speech_mic():
            sp = _speech_pcm_100ms()
            while not stop_ev.is_set():
                yield sp
                await asyncio.sleep(0.03)

        def cap():
            im = Image.new("RGB", (160, 100), (40, 60, 80))
            buf = BytesIO()
            im.save(buf, format="PNG")
            return {"data": base64.b64encode(buf.getvalue()).decode("ascii"), "mime_type": "image/png", "secure_rects": []}

        async def stopper():
            await asyncio.sleep(0.85)
            stop_ev.set()

        st = asyncio.create_task(stopper())
        await run_live_desktop(
            None,
            session_factory=make_sock,
            socket_lifecycle="turn_scoped",
            ptt_gated=False,
            open_on_speech=True,
            turn_end_idle_s=0.10,
            suspend_socket_on_slow_tool_s=0.08,
            speak_replies=True,
            socket_metrics=metrics,
            audio=continuous_speech_mic(),
            capture=cap,
            on_event=events_seen.append,
            interval=1.0,
            allow_desktop_control=True,
            tool_executor=slow_click,
            safety_gate=None,
            stop_signal=stop_ev,
        )
        await st

        error_events = [e for e in events_seen if e.kind == "error"]
        assert error_events == [], f"Unexpected error events: {error_events}"
        assert len(sockets) >= 1
        # Initial video frame MUST arrive on Socket #1 BEFORE the first audio chunk!
        assert sockets[0].wire_order[0] == "video", f"Expected video frame first, got {sockets[0].wire_order[:5]}"

    asyncio.run(_scenario())


def test_bridge_keeps_single_gemini_socket_across_multistep_click_compose_then_type_text():
    """LiveDesktopRuntimeBridge executes 'click Compose' -> fresh frame -> 'type hello my name is alex' on ONE socket without dropping context."""
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    executed_tools: list[tuple[str, dict[str, Any]]] = []
    created_sockets: list[Any] = []
    errors_seen: list[str] = []
    color_state = [(30, 40, 50)]

    class MultiStepGeminiSocket:
        def __init__(self, idx: int) -> None:
            self.idx = idx
            self._ws = object()
            self._closed = False
            self.frames_received = 0
            self.q: asyncio.Queue[LiveDuplexEvent | None] = asyncio.Queue()
            self._triggered = False

        async def connect(self) -> None:
            self.q.put_nowait(LiveDuplexEvent("created", {"interaction_id": f"multi-{self.idx}"}))

        async def send_video_frame(self, _img: Any, *, force: bool = False) -> bool:
            self.frames_received += 1
            return True

        async def send_audio_pcm(self, _pcm: bytes) -> None:
            if not self._triggered:
                self._triggered = True
                self.q.put_nowait(
                    LiveDuplexEvent(
                        "transcript_user",
                        {"text": "Go into the compose and write hello my name is alex", "final": True},
                    )
                )
                self.q.put_nowait(
                    LiveDuplexEvent(
                        "tool_call",
                        {"call_id": "step-1-click", "name": "click", "arguments": {"norm_x": 0.1, "norm_y": 0.25}},
                    )
                )

        async def send_tool_result(self, call_id: str, name: str, result: Any, *, is_error: bool = False) -> None:
            if call_id == "step-1-click":
                # Must still be on Socket #1 AND must have received the fresh post-click frame!
                assert self.idx == 1
                assert self.frames_received >= 2, f"Expected initial + post-click frame, got {self.frames_received}"
                self.q.put_nowait(
                    LiveDuplexEvent(
                        "tool_call",
                        {"call_id": "step-2-type", "name": "type_text", "arguments": {"text": "hello my name is alex"}},
                    )
                )
            elif call_id == "step-2-type":
                assert self.idx == 1
                self.q.put_nowait(LiveDuplexEvent("transcript_model", {"text": "Done.", "final": True}))
                self.q.put_nowait(LiveDuplexEvent("turn_complete", {}))
            else:
                self.q.put_nowait(LiveDuplexEvent("error", {"message": "Unknown function_result call_id."}))

        async def events(self):
            while not self._closed:
                ev = await self.q.get()
                if ev is None:
                    return
                yield ev

        async def close(self) -> None:
            self._closed = True
            self.q.put_nowait(None)

    def session_factory(_prov: str, **_kw: Any):
        s = MultiStepGeminiSocket(len(created_sockets) + 1)
        created_sockets.append(s)
        return s

    async def slow_executor(name: str, args: Any) -> dict[str, Any]:
        # Simulate real 0.65s AX + verifier latency (> old 0.40s slow_tool threshold!)
        await asyncio.sleep(0.65)
        color_state[0] = (90, 140, 200) if name == "click" else (120, 180, 220)
        executed_tools.append((name, dict(args)))
        return {"ok": True, "verified": True}

    async def speech_then_quiet_mic(_mic: LiveMicOption, stop_flag: threading.Event):
        sp = _speech_pcm_100ms()
        for _ in range(5):
            if stop_flag.is_set():
                return
            yield sp
            await asyncio.sleep(0.03)
        silent = b"\x00\x00" * 1600
        while not stop_flag.is_set():
            yield silent
            await asyncio.sleep(0.05)

    def cap_factory(_disp):
        def _cap():
            im = Image.new("RGB", (320, 200), color_state[0])
            buf = BytesIO()
            im.save(buf, format="PNG")
            return {"data": base64.b64encode(buf.getvalue()).decode("ascii"), "mime_type": "image/png", "display_id": "1", "secure_rects": []}

        return _cap

    disp = LiveDisplayOption("1", "Main", 1512, 982, 0, 0, scale_factor=2.0, is_primary=True)
    sel = LiveSessionSelection(
        provider="gemini",
        model="gemini-live-duplex-1",
        model_label="Gemini Live Duplex 1 (Gemini)",
        model_implemented=True,
        displays=(disp,),
        microphone=LiveMicOption("System Default", "System Default"),
        system_audio=False,
        desktop_control=True,
    )

    bridge = LiveDesktopRuntimeBridge(
        session_factory=session_factory,
        api_key_resolver=lambda _p: "key",
        display_capture_factory=cap_factory,
        display_present_fn=lambda _did: True,
        mic_stream_factory=speech_then_quiet_mic,
        tool_executor=slow_executor,
        overlay_factory=lambda *_a, **_k: None,
        keyboard_monitor_factory=lambda: None,
        caption_factory=lambda: None,
        speak_replies=False,
        require_foreground_approval=False,
        background_only_pointer=True,
        socket_lifecycle="turn_scoped",
        ptt_gated=False,
        open_on_speech=True,
        sync_with_active_chat=False,
    )
    bridge.event_received.connect(lambda ev: errors_seen.append(str(ev.data)) if getattr(ev, "kind", "") == "error" else None)

    bridge.start(sel)
    try:
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline and len(executed_tools) < 2:
            app.processEvents()
            time.sleep(0.03)
        assert errors_seen == [], f"Unexpected Live errors: {errors_seen}"
        assert [t[0] for t in executed_tools] == ["click", "type_text"]
        assert executed_tools[1][1]["text"] == "hello my name is alex"
        assert len(created_sockets) == 1, f"Expected 1 continuous turn socket across both steps, got {len(created_sockets)}"
    finally:
        bridge.stop("test_done")
        app.processEvents()

    # Also verify Gemini nested error dict extracts human message cleanly
    ev = parse_wire_event({"event_type": "error", "error": {"message": "Unknown function_result call_id.", "code": "invalid_request"}})
    assert ev[0].data["message"] == "Unknown function_result call_id."


def test_window_control_type_text_falls_back_to_pid_unicode_for_gmail_contenteditable(monkeypatch):
    """Web contenteditable composers (e.g. Gmail Compose body) lack AXValue/AXSelectedText readback;
    WindowControl.keyboard('type_text', ...) must post Unicode events to the target PID while blocking AXSecureTextField.
    """
    from distr.core.agent.services.live.live_control import WindowControl

    posted_unicode: list[tuple[int, str, bool]] = []

    class FakeQuartz:
        kCGEventSourceStatePrivate = 1
        kCGEventSourceUserData = 42

        def CGEventSourceCreate(self, _state: int) -> object:
            return object()

        def CGEventSourceSetUserData(self, _src: object, _tag: int) -> None:
            pass

        def CGEventCreateKeyboardEvent(self, _src: object, keycode: int, down: bool) -> dict[str, Any]:
            return {"keycode": keycode, "down": down, "text": ""}

        def CGEventKeyboardSetUnicodeString(self, ev: dict[str, Any], _u16_len: int, chunk: str) -> None:
            ev["text"] = chunk

        def CGEventSetIntegerValueField(self, _ev: dict[str, Any], _field: int, _val: int) -> None:
            pass

        def CGEventPostToPid(self, pid: int, ev: dict[str, Any]) -> None:
            posted_unicode.append((pid, str(ev.get("text") or ""), bool(ev.get("down"))))

    win_obj = object()
    field_state = {"subrole": None}

    class FakeAX:
        def AXUIElementCreateApplication(self, _pid: int) -> str:
            return "app"

        def AXUIElementSetAttributeValue(self, *_a: Any) -> int:
            return -25205  # kAXErrorAttributeUnsupported on contenteditable div

    def fake_attr(elem: Any, name: str) -> Any:
        if elem == "app" and name == "AXFocusedWindow":
            return win_obj
        if elem == "app" and name == "AXFocusedUIElement":
            return "compose_body_div"
        if elem == "compose_body_div":
            if name == "AXSubrole":
                return field_state["subrole"]
            if name == "AXWindow":
                return win_obj
            if name == "AXRole":
                return "AXGroup"
            if name == "AXValue":
                return None
        return None

    class FakeBg:
        _q = FakeQuartz()
        _ax = FakeAX()
        _attr = staticmethod(fake_attr)

    disp = LiveDisplayOption("3", "DELL S2421HN", 1920, 1080, 0, 0, scale_factor=1.0, is_primary=False)
    wc = WindowControl(FakeBg(), (disp,))
    wc.target = (4242, 99)
    monkeypatch.setattr(wc, "safe", lambda: True)
    monkeypatch.setattr(WindowControl, "_matches", classmethod(lambda _cls, w, wid: w is win_obj and wid == 99))

    out = wc.keyboard("type_text", {"text": "hello my name is alex"})
    assert out == {"ok": True, "via": "pid-unicode"}
    keydown_chunks = "".join(chunk for pid, chunk, down in posted_unicode if pid == 4242 and down)
    assert keydown_chunks == "hello my name is alex"

    # Password / secure fields must still fail closed (return None, zero events posted)
    posted_unicode.clear()
    field_state["subrole"] = "AXSecureTextField"
    assert wc.keyboard("type_text", {"text": "secret"}) is None
    assert posted_unicode == []


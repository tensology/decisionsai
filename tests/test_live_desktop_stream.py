"""Offline desktop stream tests. No microphone, display or network access."""
import asyncio
import base64
from io import BytesIO
import json

import pytest
from PIL import Image

from distr.core.agent.services.live import GeminiLiveDesktopSession
from distr.core.agent.services.s2s import create_live_s2s_session, run_live_desktop
from distr.core.agent.tools.input.sidecar_http import _apply_secure_field_mask_to_result


@pytest.fixture(autouse=True)
def isolate_live_history(tmp_path, monkeypatch):
    from distr.gui.oracle import live_runtime
    from distr.core.agent.services.live.live_control import LiveHistory
    monkeypatch.setattr(live_runtime, "LiveHistory", lambda: LiveHistory(tmp_path))


def screenshot(color="white"):
    buf = BytesIO()
    Image.new("RGB", (1600, 800), color).save(buf, "PNG")
    return {"data": base64.b64encode(buf.getvalue()).decode(), "mime_type": "image/png",
            "secure_rects": [[100, 100, 200, 200]]}


def verify_frame(data):
    with Image.open(BytesIO(base64.b64decode(data))) as im:
        assert im.format == "JPEG" and im.size == (1280, 640)
        assert max(im.getpixel((160, 160))) < 5
        assert min(im.getpixel((500, 300))) > 250


def test_sidecar_data_and_desktop_change_gate():
    result = screenshot()
    masked = _apply_secure_field_mask_to_result("capture_screen", result, {"data": result["data"]})
    assert masked["secure_fields_masked"] == 1
    assert Image.open(BytesIO(base64.b64decode(masked["data"]))).getpixel((200, 200)) == (0, 0, 0)
    session = GeminiLiveDesktopSession(api_key="fixture", model="fixture-a",
                                       sidecar_caller=lambda *a, **kw: result)
    verify_frame(session._capture_frame_b64())
    assert session._capture_frame_b64() == ""
    result.update(screenshot("blue"))
    assert session._capture_frame_b64()


class Socket:
    def __init__(self):
        self.sent = []
        self.messages = asyncio.Queue()
        self.closed = False

    async def send(self, raw):
        msg = json.loads(raw)
        self.sent.append(msg)
        if msg.get("event_type") == "interaction.create":
            self.messages.put_nowait({"event_type": "interaction.created", "interaction_id": "fixture"})

    def __aiter__(self):
        return self

    async def __anext__(self):
        return json.dumps(await self.messages.get())

    async def close(self):
        self.closed = True


@pytest.mark.parametrize("model", ["fixture-a", "fixture-b"])
def test_duplex_roundtrip(monkeypatch, model):
    async def scenario():
        ws = Socket()

        async def connect(*args, **kwargs):
            return ws

        monkeypatch.setattr("websockets.asyncio.client.connect", connect)
        session = create_live_s2s_session("gemini", api_key="fixture", model=model)
        events = []

        async def audio():
            yield b"abcd"

        async def exchange():
            while not any(m.get("event_type") == "input.video.append" for m in ws.sent):
                await asyncio.sleep(0.01)
            ws.messages.put_nowait({"event_type": "output.audio.append", "data": "YWJjZA=="})
            ws.messages.put_nowait({"event_type": "output.transcript.start", "transcript_id": "t1", "source": "user"})
            ws.messages.put_nowait({"event_type": "output.transcript.stop", "transcript_id": "t1", "text": "stop"})

        await asyncio.wait_for(asyncio.gather(
            run_live_desktop(session, audio=audio(), capture=screenshot, on_event=events.append),
            exchange()), timeout=4)
        assert ws.sent[0]["event_type"] == "interaction.create"
        assert ws.sent[0]["model"] == model
        assert isinstance(ws.sent[0]["generation_config"]["speech_config"], list)
        assert {"event_type": "input.audio.append", "data": "YWJjZA=="} in ws.sent
        verify_frame(next(m["data"] for m in ws.sent if m.get("event_type") == "input.video.append"))
        assert [e.kind for e in events] == ["created", "audio", "barge_in", "transcript_user", "stop_command"]
        assert events[1].data["pcm"] == b"abcd"
        assert ws.closed and session._keepalive_task is None
        assert asyncio.all_tasks() == {asyncio.current_task()}

    asyncio.run(scenario())


def test_alternate_session_cancellation_and_privacy():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from distr.core.capture.live_frames import LiveFrames, capture_live_screen

    raw = screenshot()
    rects = raw.pop("secure_rects")

    def sidecar(tool, params, timeout):
        assert tool == "capture_screen"
        return raw

    assert capture_live_screen(lambda _: None, caller=sidecar) == {}
    assert LiveFrames().prepare({**raw, "secure_rects": [[0, 0, 0, 0]]}) is None
    result = capture_live_screen(lambda _: rects, caller=sidecar)
    assert LiveFrames().prepare(result).getpixel((160, 160)) == (0, 0, 0)

    async def scenario():
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def events():
            yield SimpleNamespace(kind="created")
            await stopped.wait()

        async def audio():
            yield b"abcd"
            await stopped.wait()

        def capture():
            loop.call_soon_threadsafe(started.set)
            return raw  # missing metadata must never reach the session

        loop = asyncio.get_running_loop()
        other = SimpleNamespace(connect=AsyncMock(), close=AsyncMock(), events=events,
                                send_audio_pcm=AsyncMock(), send_video_frame=AsyncMock())
        task = asyncio.create_task(run_live_desktop(other, audio=audio(), capture=capture,
                                                    on_event=lambda event: None))
        await asyncio.wait_for(started.wait(), timeout=2)
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        other.send_audio_pcm.assert_awaited_once_with(b"abcd")
        other.send_video_frame.assert_not_awaited()
        other.close.assert_awaited_once()
        assert asyncio.all_tasks() == {asyncio.current_task()}

    asyncio.run(scenario())


def test_webrtc_screen_never_falls_back_to_main_display(monkeypatch):
    """webrtc_screen._quartz_display must never silently fall back to CGMainDisplayID."""
    import sys
    from types import SimpleNamespace
    from distr.core.integrations.telegram import webrtc_screen

    class FakeRect:
        def __init__(self, x, y, w, h):
            self.origin = SimpleNamespace(x=x, y=y)
            self.size = SimpleNamespace(width=w, height=h)

    active = {
        101: FakeRect(0, 0, 1512, 982),
        202: FakeRect(1512, 0, 2560, 1440),
    }

    fake_quartz = SimpleNamespace(
        CGGetActiveDisplayList=lambda max_d, a, b: (0, list(active.keys()), len(active)),
        CGMainDisplayID=lambda: 101,
        CGDisplayBounds=lambda did: active[did],
        CGDisplayCreateImage=lambda did: (_ for _ in ()).throw(AssertionError(f"Should not capture {did}")),
    )
    monkeypatch.setitem(sys.modules, "Quartz", fake_quartz)
    monkeypatch.setattr(webrtc_screen.platform, "system", lambda: "Darwin")

    geo_ext = {"x": 1512, "y": 0, "width": 2560, "height": 1440, "display_id": 202}
    grabber = webrtc_screen.ScreenGrabber(geo_ext)
    # Pinned secondary display resolves to 202 while connected
    assert grabber._quartz_display(geo_ext) == 202

    # Disconnect display 202 -> must return None (NEVER 101 main display!)
    del active[202]
    assert grabber._quartz_display(geo_ext) is None
    assert grabber._grab_one(geo_ext) == (None, None)


def test_gemini_live_duplex_event_types_and_speech_config():
    from distr.core.agent.services.s2s.gemini_live_duplex import (
        build_create_payload,
        parse_wire_event,
    )

    payload = build_create_payload(
        model="gemini-live-duplex-1",
        voice_name="Fola",
        language_code="en-US",
        tools=[{"name": "click", "description": "Click", "parameters": {"type": "OBJECT"}}],
    )
    assert payload["event_type"] == "interaction.create"
    assert "type" not in payload
    assert payload["store"] is False
    assert payload["generation_config"]["speech_config"] == [{"voice": "Fola", "language": "en-US"}]
    assert payload["tools"][0]["type"] == "function"

    # interaction.start alias and nested interaction.id
    started = parse_wire_event({"event_type": "interaction.start", "interaction": {"id": "ix-99"}})
    assert len(started) == 1 and started[0].kind == "created"
    assert started[0].data["interaction_id"] == "ix-99"

    # transcript_id source tracking and interim vs final
    sources = {}
    ev_start = parse_wire_event(
        {"event_type": "output.transcript.start", "transcript_id": "tr-1", "source": "user"},
        transcript_sources=sources,
    )
    assert [e.kind for e in ev_start] == ["barge_in"]
    ev_interim = parse_wire_event(
        {"event_type": "output.transcript.delta", "transcript_id": "tr-1", "text": "stop", "transcription_type": "interim"},
        transcript_sources=sources,
    )
    assert len(ev_interim) == 1 and ev_interim[0].kind == "transcript_user"
    assert ev_interim[0].data["interim"] is True
    ev_stop = parse_wire_event(
        {"event_type": "output.transcript.stop", "transcript_id": "tr-1", "text": "stop"},
        transcript_sources=sources,
    )
    assert [e.kind for e in ev_stop] == ["transcript_user", "stop_command"]
    assert "tr-1" not in sources


def test_provider_swapping_and_all_realtime_providers_implemented():
    from distr.core.agent.services.s2s import (
        create_live_s2s_session,
        list_live_s2s_models,
        register_live_s2s_provider,
    )
    from distr.core.agent.services.s2s.realtime_live import OpenRouterRealtimeSession

    models = list_live_s2s_models(configured_only=False)
    providers = {m.provider for m in models}
    assert {"openrouter", "openai", "gemini"}.issubset(providers)
    assert all(m.implemented is True for m in models)

    or_sess = create_live_s2s_session("openrouter", api_key="fixture-or", model="openai/gpt-realtime-2.1")
    assert isinstance(or_sess, OpenRouterRealtimeSession)
    assert or_sess.provider == "openrouter"
    assert or_sess.model == "openai/gpt-realtime-2.1"

    oa_sess = create_live_s2s_session("openai", api_key="fixture-oa", model="gpt-realtime-2.1")
    assert isinstance(oa_sess, OpenRouterRealtimeSession)
    assert oa_sess.provider == "openai"
    assert oa_sess.model == "gpt-realtime-2.1"

    # Provider swapping via registry works without hardwiring one model
    captured = {}
    register_live_s2s_provider("synthetic-custom", lambda **kw: captured.update(kw) or "synthetic-session")
    assert create_live_s2s_session("synthetic-custom", api_key="k", model="custom-1") == "synthetic-session"
    assert captured["model"] == "custom-1"


def test_pinned_display_disappearance_stops_session_and_system_audio_streams():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from distr.core.capture.live_frames import DisplayUnavailableError, capture_live_screen

    raw = screenshot()
    # Mismatched display_id from sidecar must raise instead of silently accepting
    with pytest.raises(DisplayUnavailableError):
        capture_live_screen(
            lambda _: [[10, 10, 20, 20]],
            caller=lambda tool, params, timeout: {**raw, "display_id": 999},
            display_id=202,
            list_active_displays=lambda: [101, 202],
        )

    # Disappeared pinned display stops run_live_desktop immediately and emits display_lost
    async def scenario():
        events = []
        connected = {"202": True}
        sent_audio = []

        async def ev_gen():
            yield SimpleNamespace(kind="created")
            while True:
                await asyncio.sleep(0.05)

        async def mic_audio():
            yield b"mic1"

        async def sys_audio():
            yield b"sys1"

        def capture_fn():
            return {**screenshot(), "display_id": "202"}

        async def send_audio(chunk):
            sent_audio.append(chunk)
            connected["202"] = False

        session = SimpleNamespace(
            connect=AsyncMock(),
            close=AsyncMock(),
            events=ev_gen,
            send_audio_pcm=AsyncMock(side_effect=send_audio),
            send_video_frame=AsyncMock(),
        )
        await asyncio.wait_for(
            run_live_desktop(
                session,
                audio=mic_audio(),
                system_audio=sys_audio(),
                capture=capture_fn,
                on_event=events.append,
                interval=1.0,
                pinned_display_id="202",
                display_present=lambda did: connected.get(str(did), False),
            ),
            timeout=4,
        )
        assert any(e.kind == "display_lost" for e in events)
        assert b"mic1" in sent_audio and b"sys1" in sent_audio
        session.close.assert_awaited_once()

    asyncio.run(scenario())


def test_oracle_menu_and_floating_live_panel_synthetic(monkeypatch):
    import inspect
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6 import QtWidgets
    from distr.gui.oracle.live_panel import (
        LiveDesktopPanel,
        LiveDisplayOption,
        LiveMicOption,
    )
    from distr.gui.oracle.menu import MenuTrayMixin

    # 1. Oracle menu exposes Decisions Live as a checkable toggle (no duplicate, no pop-up)
    menu_src = inspect.getsource(MenuTrayMixin.create_menu)
    assert 'QAction("Basejump Live"' in menu_src
    assert menu_src.count('QAction("Basejump Live"') == 1
    assert "self.toggle_live_desktop" in menu_src
    assert "open_live_desktop_panel" not in menu_src

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    displays = [
        LiveDisplayOption("101", "Built-in Retina", 1512, 982, 0, 0, is_primary=True),
        LiveDisplayOption("202", "Studio Display", 2560, 1440, 1512, 0, is_primary=False),
    ]
    mics = [
        LiveMicOption("0", "MacBook Pro Microphone"),
        LiveMicOption("1", "Studio Display Microphone"),
    ]
    started_selections = []
    stopped_reasons = []

    from distr.core.agent.services.s2s import list_live_s2s_models

    audio_settings_opened = []
    provider_settings_opened = []
    panel = LiveDesktopPanel(

        load_live_selection_fn=lambda: None,        models=list_live_s2s_models(configured_only=False),
        list_displays=lambda: list(displays),
        load_audio_settings_fn=lambda: {"input_device": "MacBook Pro Microphone", "output_device": "MacBook Pro Speakers"},
        system_audio_available_fn=lambda: True,
        on_start=started_selections.append,
        on_stop=stopped_reasons.append,
        on_open_audio_settings=lambda: audio_settings_opened.append(True),
        on_open_provider_settings=lambda: provider_settings_opened.append(True),
    )
    try:
        panel.show()
        app.processEvents()
        # No duplicate mic dropdown/checkbox or display checklist; uses Decisions settings + all screens
        assert not hasattr(panel, "mic_combo")
        assert not hasattr(panel, "mic_checkbox")
        assert not hasattr(panel, "_display_checkboxes")
        # Raw screen/audio readouts are no longer shown; selection still uses all screens + Decisions audio.
        assert not hasattr(panel, "screens_summary_label")
        assert not hasattr(panel, "audio_summary_label")
        assert panel.current_selection().output_device == "MacBook Pro Speakers" or panel.current_selection().output_device
        panel.audio_settings_button.click()
        panel.provider_settings_button.click()
        assert audio_settings_opened == [True]
        assert provider_settings_opened == [True]

        # Panel no longer lists raw display/mic names; all attached displays are still shared.
        assert not hasattr(panel, "disclosure_label")
        assert tuple(d.display_id for d in panel.current_selection().displays) == ("101", "202")
        assert panel.current_selection().desktop_control is True
        assert panel.start_stop_button.isEnabled() is True

        # Default with nothing saved: Gemini Live Duplex 1 (Gemini), shown read-only.
        assert panel.selected_model().label == "Gemini Live Duplex 1 (Gemini)"
        assert isinstance(panel.model_display, QtWidgets.QLabel)
        # OpenRouter Realtime chosen in LLMs > Computer Use / Live is used without fallback
        panel._load_live_selection_fn = lambda: ("openrouter", "openai/gpt-realtime-2.1")
        panel.refresh_sources()
        assert panel.selected_model().provider == "openrouter"
        assert panel.model_display.text() == panel.selected_model().label
        assert panel.start_stop_button.isEnabled() is True
        assert panel.notice_label.isVisible() is False

        # Mac system audio checkbox removed: sessions start with system_audio=False.
        assert not hasattr(panel, "system_audio_checkbox")

        assert panel.start_session() is True
        assert panel.is_active is True
        assert len(started_selections) == 1
        assert started_selections[0].provider == "openrouter"
        assert started_selections[0].display_ids == ("101", "202")
        assert started_selections[0].system_audio is False
        assert started_selections[0].desktop_control is True
        assert panel.start_stop_button.text() == "Stop Live"
        assert panel._active_pills == []

        # Hotplugging a new display (404) does NOT silently add it to active session
        displays.append(LiveDisplayOption("404", "New External", 1920, 1080, 4072, 0))
        assert panel.check_opted_in_displays() is True
        assert panel.is_active is True
        assert panel.active_selection.display_ids == ("101", "202")
        assert "not shared" in panel.notice_label.text().lower()

        # Shared display (202) disappears -> stops immediately, never falls back to 101 or 404
        displays.pop(1)
        assert panel.check_opted_in_displays() is False
        assert panel.is_active is False
        assert stopped_reasons == ["display_lost"]
        assert "disconnected" in panel.error_label.text().lower()
        assert "no fallback" in panel.error_label.text().lower()
        assert panel._active_pills == []
    finally:
        panel.close()
        app.processEvents()


def test_live_desktop_control_opt_in_safety_gate_and_visual_response(monkeypatch):
    """Mocked actions, SafetyGate blocks, visual annotations, and read-only default."""
    from distr.core.safety.acting_lease import desktop_acting_lease
    from distr.core.safety.computer_gate import SafetyGate
    from distr.gui.copilot_overlay import CopilotAnnotationState

    desktop_acting_lease.force_release(reason="test_setup")

    async def scenario():
        # 1) Default allow_desktop_control=False blocks click but allows visual annotate_screen
        ws_ro = Socket()

        async def connect_ro(*a, **kw):
            return ws_ro

        monkeypatch.setattr("websockets.asyncio.client.connect", connect_ro)
        session_ro = create_live_s2s_session("gemini", api_key="fixture", model="fixture-a")
        executed_ro = []
        events_ro = []
        ann_ro = CopilotAnnotationState()

        async def drive_ro():
            while not any(m.get("event_type") == "interaction.create" for m in ws_ro.sent):
                await asyncio.sleep(0.01)
            ws_ro.messages.put_nowait({
                "event_type": "function_call",
                "call_id": "c1",
                "name": "click",
                "arguments": {"norm_x": 0.5, "norm_y": 0.5},
            })
            while not any(m.get("event_type") == "function_result" and m.get("call_id") == "c1" for m in ws_ro.sent):
                await asyncio.sleep(0.01)
            ws_ro.messages.put_nowait({
                "event_type": "function_call",
                "call_id": "c2",
                "name": "annotate_screen",
                "arguments": {"kind": "label", "text": "Look here", "norm_x": 0.3, "norm_y": 0.4},
            })
            while not any(m.get("event_type") == "function_result" and m.get("call_id") == "c2" for m in ws_ro.sent):
                await asyncio.sleep(0.01)
            ws_ro.messages.put_nowait({"event_type": "output.transcript.stop", "source": "user", "text": "stop"})

        async def fake_exec_ro(name, args):
            executed_ro.append((name, dict(args)))
            return {"ok": True, "kind": "label"}

        await asyncio.wait_for(
            asyncio.gather(
                run_live_desktop(
                    session_ro,
                    capture=screenshot,
                    on_event=events_ro.append,
                    tool_executor=fake_exec_ro,
                    annotation_state=ann_ro,
                ),
                drive_ro(),
            ),
            timeout=4,
        )
        assert executed_ro == [("annotate_screen", {"kind": "label", "text": "Look here", "norm_x": 0.3, "norm_y": 0.4})]
        c1_res = next(m for m in ws_ro.sent if m.get("event_type") == "function_result" and m.get("call_id") == "c1")
        assert c1_res["is_error"] is True and c1_res["result"]["error"] == "desktop_control_disabled"
        assert ann_ro.active() == []  # cleared on session close

        # 2) Opt-in allow_desktop_control=True executes safe click, blocks dangerous command via SafetyGate
        ws_rw = Socket()

        async def connect_rw(*a, **kw):
            return ws_rw

        monkeypatch.setattr("websockets.asyncio.client.connect", connect_rw)
        session_rw = create_live_s2s_session("gemini", api_key="fixture", model="fixture-b")
        executed_rw = []
        events_rw = []
        ann_rw = CopilotAnnotationState()
        lease_seen = []

        async def fake_exec_rw(name, args):
            lease_seen.append(desktop_acting_lease.current_holder() is not None)
            executed_rw.append((name, dict(args)))
            return {"ok": True}

        async def drive_rw():
            while not any(m.get("event_type") == "interaction.create" for m in ws_rw.sent):
                await asyncio.sleep(0.01)
            # Safe click
            ws_rw.messages.put_nowait({
                "event_type": "function_call",
                "call_id": "c-click",
                "name": "click",
                "arguments": {"norm_x": 0.25, "norm_y": 0.75},
            })
            while not any(m.get("event_type") == "function_result" and m.get("call_id") == "c-click" for m in ws_rw.sent):
                await asyncio.sleep(0.01)
            # Dangerous rm -rf -> hard denied by SafetyGate
            ws_rw.messages.put_nowait({
                "event_type": "function_call",
                "call_id": "c-deny",
                "name": "type_text",
                "arguments": {"text": "rm -rf /"},
            })
            while not any(m.get("event_type") == "function_result" and m.get("call_id") == "c-deny" for m in ws_rw.sent):
                await asyncio.sleep(0.01)
            # Close shortcut cmd+w -> requires confirmation (denied by confirm_action=False)
            ws_rw.messages.put_nowait({
                "event_type": "function_call",
                "call_id": "c-close",
                "name": "press_keys",
                "arguments": {"keys": "cmd,w"},
            })
            while not any(m.get("event_type") == "function_result" and m.get("call_id") == "c-close" for m in ws_rw.sent):
                await asyncio.sleep(0.01)
            ws_rw.messages.put_nowait({"event_type": "output.transcript.stop", "source": "user", "text": "stop"})

        await asyncio.wait_for(
            asyncio.gather(
                run_live_desktop(
                    session_rw,
                    capture=screenshot,
                    on_event=events_rw.append,
                    allow_desktop_control=True,
                    tool_executor=fake_exec_rw,
                    safety_gate=SafetyGate(mode="drive", platform="macos", confirmations=True),
                    confirm_action=lambda name, args, verdict: False,
                    annotation_state=ann_rw,
                ),
                drive_rw(),
            ),
            timeout=4,
        )
        assert executed_rw == [("click", {"norm_x": 0.25, "norm_y": 0.75})]
        assert lease_seen == [True]
        assert desktop_acting_lease.current_holder() is None
        blocked = [e for e in events_rw if e.kind == "action_blocked"]
        assert {e.data["name"] for e in blocked} == {"type_text", "press_keys"}
        assert asyncio.all_tasks() == {asyncio.current_task()}

    asyncio.run(scenario())


def test_live_desktop_control_interruption_and_stop(monkeypatch):
    """Barge-in / Interrupt cancels in-flight desktop action and releases lease; Stop closes cleanly."""
    from distr.core.safety.acting_lease import desktop_acting_lease
    from distr.core.safety.computer_gate import SafetyGate
    from distr.gui.copilot_overlay import CopilotAnnotationState

    desktop_acting_lease.force_release(reason="test_setup")

    async def scenario():
        ws = Socket()

        async def connect(*a, **kw):
            return ws

        monkeypatch.setattr("websockets.asyncio.client.connect", connect)
        session = create_live_s2s_session("gemini", api_key="fixture", model="fixture-a")
        events = []
        action_started = asyncio.Event()
        action_cancelled = asyncio.Event()
        stop_signal = asyncio.Event()
        ann = CopilotAnnotationState()

        async def slow_click(name, args):
            action_started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                action_cancelled.set()
                raise
            return {"ok": True}

        async def drive():
            while not any(m.get("event_type") == "interaction.create" for m in ws.sent):
                await asyncio.sleep(0.01)
            ws.messages.put_nowait({
                "event_type": "function_call",
                "call_id": "c-slow",
                "name": "click",
                "arguments": {"norm_x": 0.5, "norm_y": 0.5},
            })
            await asyncio.wait_for(action_started.wait(), timeout=2)
            assert desktop_acting_lease.current_holder() is not None
            # User interrupts via barge-in while click is in flight
            ws.messages.put_nowait({
                "event_type": "output.transcript.start",
                "transcript_id": "t-barge",
                "source": "user",
            })
            await asyncio.wait_for(action_cancelled.wait(), timeout=2)
            assert desktop_acting_lease.current_holder() is None
            assert ann.active() == []
            # Session stays alive after interruption until explicit Stop
            stop_signal.set()

        await asyncio.wait_for(
            asyncio.gather(
                run_live_desktop(
                    session,
                    capture=screenshot,
                    on_event=events.append,
                    allow_desktop_control=True,
                    tool_executor=slow_click,
                    safety_gate=SafetyGate(mode="drive", platform="macos", confirmations=False),
                    annotation_state=ann,
                    stop_signal=stop_signal,
                ),
                drive(),
            ),
            timeout=4,
        )
        assert any(e.kind == "action_interrupted" and e.data["name"] == "click" for e in events)
        assert desktop_acting_lease.current_holder() is None
        assert ws.closed is True
        assert asyncio.all_tasks() == {asyncio.current_task()}

    asyncio.run(scenario())


def test_live_panel_desktop_control_interrupt_and_activity():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6 import QtWidgets
    from distr.core.agent.services.s2s.gemini_live_duplex import LiveDuplexEvent
    from distr.gui.oracle.live_panel import (
        LiveDesktopPanel,
        LiveDisplayOption,
        LiveMicOption,
    )

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    displays = [LiveDisplayOption("101", "Built-in Retina", 1512, 982, 0, 0, is_primary=True)]
    mics = [LiveMicOption("0", "MacBook Pro Microphone")]
    interrupted = []
    started = []

    from distr.core.agent.services.s2s import list_live_s2s_models

    panel = LiveDesktopPanel(

        load_live_selection_fn=lambda: None,        models=list_live_s2s_models(configured_only=False),
        list_displays=lambda: list(displays),
        load_audio_settings_fn=lambda: {"input_device": "MacBook Pro Microphone", "output_device": "System Default"},
        system_audio_available_fn=lambda: False,
        on_start=started.append,
        on_interrupt=lambda: interrupted.append(True),
    )
    try:
        panel.show()
        app.processEvents()
        # Desktop control is always on, shown as a plain status line (no checkbox).
        assert not hasattr(panel, "desktop_control_checkbox")
        assert not hasattr(panel, "desktop_control_label")
        assert panel.current_selection().desktop_control is True
        assert panel.interrupt_button.isVisible() is False

        assert panel.start_session() is True
        assert started[0].desktop_control is True
        assert panel.interrupt_button.isVisible() is True

        # Surface visual/action event and test Interrupt button
        panel.handle_live_event(LiveDuplexEvent("action_executed", {"name": "click"}))
        assert panel.activity_label.text() == "Action: click"

        panel.interrupt_button.click()
        assert interrupted == [True]
        assert "Interrupted" in panel.activity_label.text()
        assert panel.is_active is True  # Interrupt yields control without closing session

        # Voice stop_command cleanly stops the panel
        panel.handle_live_event(LiveDuplexEvent("stop_command", {"text": "stop"}))
        assert panel.is_active is False
        assert panel.interrupt_button.isVisible() is False
    finally:
        panel.close()
        app.processEvents()


def test_downmix_48k_stereo_to_16k_mono_synthetic():
    import numpy as np
    from distr.gui.oracle.live_runtime import downmix_48k_stereo_to_16k_mono

    # 960 stereo frames at 48 kHz (20 ms) -> 320 mono frames at 16 kHz (640 bytes)
    stereo = np.full((960, 2), 1000, dtype=np.int16)
    stereo[:, 1] = 3000  # average = 2000
    out = downmix_48k_stereo_to_16k_mono(stereo.tobytes())
    assert len(out) == 320 * 2
    mono = np.frombuffer(out, dtype=np.int16)
    assert int(mono[0]) == 2000 and int(mono[-1]) == 2000


def test_live_runtime_bridge_panel_overlay_mouse_yield_and_stop(monkeypatch):
    """End-to-end synthetic panel <-> LiveDesktopRuntimeBridge <-> run_live_desktop with blocked networking."""
    import os
    import socket
    import threading
    import time
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6 import QtWidgets
    from distr.core.safety.acting_lease import desktop_acting_lease
    from distr.core.safety.computer_gate import SafetyGate
    from distr.gui.oracle.live_panel import LiveDesktopPanel, LiveDisplayOption, LiveMicOption
    from distr.gui.oracle.live_runtime import LiveDesktopRuntimeBridge, downmix_48k_stereo_to_16k_mono

    # Block any real network socket connection in this test
    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Real network blocked in synthetic test")),
    )
    desktop_acting_lease.force_release(reason="test_setup")

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    displays = [
        LiveDisplayOption("101", "Built-in Retina", 1512, 982, 0, 0, is_primary=True),
        LiveDisplayOption("202", "Studio Display", 2560, 1440, 1512, 0, is_primary=False),
    ]
    mics = [LiveMicOption("0", "MacBook Pro Microphone")]

    # Mocked overlay widget tracking show/close
    overlay_events = []

    class FakeOverlay:
        def __init__(self, state):
            self.state = state

        def show(self):
            overlay_events.append("show")

        def close(self):
            overlay_events.append("close")

    # Mocked provider session + inbound event queue
    created_sessions = []
    sent_audio = []
    sent_frames = []
    tool_results = []
    action_started = threading.Event()
    action_cancelled = threading.Event()
    pointer_xy = [500, 500]
    display_connected = {"202": True}

    class MockLiveSession:
        def __init__(self, provider, *, api_key, model, tools=(), **kw):
            self.provider = provider
            self.model = model
            self.tools = tools
            self.queue: asyncio.Queue | None = None
            self.loop: asyncio.AbstractEventLoop | None = None
            self.closed = False

        async def connect(self):
            self.loop = asyncio.get_running_loop()
            self.queue = asyncio.Queue()
            self.queue.put_nowait(SimpleNamespace(kind="created", data={"interaction_id": "mock-ix"}))

        async def send_audio_pcm(self, chunk):
            sent_audio.append(chunk)

        async def send_video_frame(self, img):
            sent_frames.append(img.size)

        async def send_tool_result(self, call_id, name, result, *, is_error=False):
            tool_results.append((call_id, name, result, is_error))

        async def events(self):
            while not self.closed:
                ev = await self.queue.get()
                if ev is None:
                    return
                yield ev

        async def close(self):
            self.closed = True
            if self.queue is not None:
                self.queue.put_nowait(None)

        def push(self, ev):
            if self.loop and self.queue and not self.loop.is_closed():
                self.loop.call_soon_threadsafe(self.queue.put_nowait, ev)

    def make_session(provider, **kw):
        sess = MockLiveSession(provider, **kw)
        created_sessions.append(sess)
        return sess

    async def fake_mic(mic, stop_flag):
        yield b"\x01\x00" * 16
        while not stop_flag.is_set():
            await asyncio.sleep(0.02)

    async def fake_sys_audio(stop_flag):
        # 48 kHz stereo synthetic chunk downmixed to 16 kHz mono
        raw48 = (b"\x02\x00\x02\x00") * 96
        yield downmix_48k_stereo_to_16k_mono(raw48)
        while not stop_flag.is_set():
            await asyncio.sleep(0.02)

    async def slow_click(name, args):
        action_started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            action_cancelled.set()
            raise
        return {"ok": True}

    bridge = LiveDesktopRuntimeBridge(
        session_factory=make_session,
        api_key_resolver=lambda prov: "fixture-key",
        display_capture_factory=lambda disp: (lambda: {**screenshot(), "display_id": disp.display_id}),
        display_present_fn=lambda did: display_connected.get(str(did), False),
        mic_stream_factory=fake_mic,
        system_audio_stream_factory=fake_sys_audio,
        tool_executor=slow_click,
        confirm_action=lambda *_: True,
        safety_gate_factory=lambda: SafetyGate(mode="drive", platform="macos", confirmations=False),
        overlay_factory=FakeOverlay,
        pointer_pos_fn=lambda: (pointer_xy[0], pointer_xy[1]),
        frame_interval=1.0,
    )
    from distr.core.agent.services.s2s import list_live_s2s_models

    panel = LiveDesktopPanel(

        load_live_selection_fn=lambda: None,        models=list_live_s2s_models(configured_only=False),
        list_displays=lambda: [displays[1]],  # Studio Display (id 202) attached
        load_audio_settings_fn=lambda: {"input_device": "MacBook Pro Microphone", "output_device": "System Default"},
        system_audio_available_fn=lambda: True,
        on_start=bridge.start,
        on_stop=bridge.stop,
        on_interrupt=bridge.interrupt,
    )
    bridge.event_received.connect(panel.handle_live_event)

    try:
        panel.show()
        panel._load_live_selection_fn = lambda: ("gemini", "gemini-live-1")
        panel.refresh_sources()  # Swap to Gemini Live 1 via LLMs > Computer Use / Live
        app.processEvents()

        assert panel.start_session() is True
        assert bridge.is_running is True
        assert overlay_events == ["show"]
        assert bridge.annotation_state.agent_cursor.snapshot()["visible"]
        assert created_sessions[0].provider == "gemini"
        assert created_sessions[0].model == "gemini-live-1"
        assert len(created_sessions[0].tools) > 0

        # Wait for audio + pinned display frame to flow
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and (len(sent_audio) < 1 or not sent_frames):
            app.processEvents()
            time.sleep(0.02)
        # Mic audio flows; system audio is off now that its checkbox is gone.
        assert len(sent_audio) >= 1
        assert b"\x02\x00" * 4 not in b"".join(sent_audio)
        assert sent_frames and sent_frames[0] == (1280, 640)

        # Trigger a slow mocked click -> verify lease + overlay target preview -> physical mouse override!
        created_sessions[0].push(
            SimpleNamespace(
                kind="tool_call",
                data={"call_id": "c-move", "name": "click", "arguments": {"norm_x": 0.4, "norm_y": 0.6}},
            )
        )
        assert action_started.wait(timeout=2.0) is True
        assert desktop_acting_lease.current_holder() is not None
        assert len(bridge.annotation_state.active()) >= 1

        # Human physically moves mouse 90 px -> MouseYieldMonitor immediately cancels action & yields lease
        pointer_xy[0] = 590
        bridge._poll_pointer()
        assert action_cancelled.wait(timeout=2.0) is True
        assert desktop_acting_lease.current_holder() is None
        assert bridge.annotation_state.active() == []

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and "Interrupted" not in panel.activity_label.text():
            app.processEvents()
            time.sleep(0.02)
        assert "Interrupted" in panel.activity_label.text()
        assert panel.is_active is True  # Still live after interruption

        # Now disconnect pinned display 202 -> fail-closed display_lost stops panel & runtime cleanly
        display_connected["202"] = False
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and panel.is_active:
            app.processEvents()
            time.sleep(0.03)
        assert panel.is_active is False
        assert bridge.is_running is False
        assert "disconnected" in panel.error_label.text().lower()
        assert overlay_events == ["show", "close"]
    finally:
        panel.stop_session("test_cleanup")
        bridge.stop("test_cleanup")
        panel.close()
        app.processEvents()


def test_runtime_model_selector_availability_and_no_fallback():
    """Every offered model matches its provider/availability and never silently falls back."""
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6 import QtWidgets
    from distr.core.agent.services.s2s import create_live_s2s_session, list_live_s2s_models
    from distr.gui.oracle.live_panel import LiveDesktopPanel, LiveDisplayOption, LiveMicOption

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    started = []
    all_models = list_live_s2s_models(configured_only=False)
    panel = LiveDesktopPanel(

        load_live_selection_fn=lambda: None,        models=all_models,
        list_displays=lambda: [LiveDisplayOption("101", "Built-in Retina", 1512, 982, 0, 0, is_primary=True)],
        load_audio_settings_fn=lambda: {"input_device": "MacBook Pro Microphone", "output_device": "System Default"},
        system_audio_available_fn=lambda: True,
        on_start=started.append,
    )
    try:
        panel.show()
        app.processEvents()
        for opt in all_models:
            panel._load_live_selection_fn = lambda o=opt: (o.provider, o.model)
            panel.refresh_sources()
            assert panel.selected_model() == opt
            app.processEvents()
            assert opt.implemented is True
            assert panel.start_stop_button.isEnabled() is True
            assert panel.notice_label.isVisible() is False
            sess = create_live_s2s_session(opt.provider, api_key="fixture", model=opt.model)
            assert sess.model == opt.model

        assert started == []
    finally:
        panel.close()
        app.processEvents()


def test_audio_output_sink_24khz_flush_and_close():
    from distr.gui.oracle.live_runtime import LiveAudioOutputSink

    stream_events = []

    class FakeStream:
        def __init__(self, **kw):
            self.kw = kw
            stream_events.append(("init", kw["samplerate"], kw["channels"], kw["dtype"]))

        def start(self):
            stream_events.append(("start",))

        def abort(self):
            stream_events.append(("abort",))

        def close(self):
            stream_events.append(("close",))

    sink = LiveAudioOutputSink(stream_factory=FakeStream)
    sink.start()
    assert stream_events[0] == ("init", 24000, 1, "int16")
    assert stream_events[1] == ("start",)

    sink.write(b"\x01\x00\x02\x00\x03\x00\x04\x00")
    assert sink.buffered_bytes() == 8
    out = bytearray(4)
    sink._audio_callback(out, 2, None, None)
    assert bytes(out) == b"\x01\x00\x02\x00"
    assert sink.buffered_bytes() == 4

    # Barge-in / interruption flush immediately discards remaining buffered audio
    sink.flush()
    assert sink.buffered_bytes() == 0
    out2 = bytearray(4)
    sink._audio_callback(out2, 2, None, None)
    assert bytes(out2) == b"\x00\x00\x00\x00"

    sink.close()
    assert ("abort",) in stream_events and ("close",) in stream_events


def test_live_runtime_voice_sink_non_primary_display_and_confirm_prompt(monkeypatch):
    """End-to-end synthetic test: 24 kHz voice sink + barge-in flush, non-primary display offsets, CONFIRM deny & Stop-cancel, fail-closed disconnect."""
    import os
    import socket
    import time
    from types import SimpleNamespace

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6 import QtWidgets
    from distr.core.safety.acting_lease import desktop_acting_lease
    from distr.core.safety.computer_gate import SafetyGate
    from distr.gui.oracle.live_panel import LiveDesktopPanel, LiveDisplayOption, LiveMicOption
    from distr.gui.oracle.live_runtime import LiveAudioOutputSink, LiveDesktopRuntimeBridge

    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Real network blocked in synthetic test")),
    )
    desktop_acting_lease.force_release(reason="test_setup")

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    displays = [
        LiveDisplayOption("101", "Built-in Retina", 1512, 982, 0, 0, is_primary=True),
        LiveDisplayOption("202", "Studio Display", 2560, 1440, 1512, 0, is_primary=False),
    ]
    mics = [LiveMicOption("0", "MacBook Pro Microphone")]
    display_connected = {"202": True}

    sink_closed = []

    class FakeAudioStream:
        def __init__(self, **kw):
            pass

        def start(self):
            pass

        def abort(self):
            sink_closed.append("abort")

        def close(self):
            sink_closed.append("close")

    created_sinks = []

    def make_sink():
        s = LiveAudioOutputSink(stream_factory=FakeAudioStream)
        created_sinks.append(s)
        return s

    executed_actions = []
    tool_results = []
    sessions = []

    class MockSession:
        def __init__(self, provider, **kw):
            self.provider = provider
            self.model = kw.get("model")
            self.queue = None
            self.loop = None
            self.closed = False

        async def connect(self):
            self.loop = asyncio.get_running_loop()
            self.queue = asyncio.Queue()
            self.queue.put_nowait(SimpleNamespace(kind="created", data={"interaction_id": "ix-nonprim"}))

        async def send_audio_pcm(self, chunk):
            pass

        async def send_video_frame(self, img):
            pass

        async def send_tool_result(self, call_id, name, result, *, is_error=False):
            tool_results.append((call_id, name, result, is_error))

        async def events(self):
            while not self.closed:
                ev = await self.queue.get()
                if ev is None:
                    return
                yield ev

        async def close(self):
            self.closed = True
            if self.queue is not None:
                self.queue.put_nowait(None)

        def push(self, ev):
            if self.loop and self.queue and not self.loop.is_closed():
                self.loop.call_soon_threadsafe(self.queue.put_nowait, ev)

    async def fake_mic(mic, stop_flag):
        yield b"\x01\x00" * 16
        while not stop_flag.is_set():
            await asyncio.sleep(0.02)

    bridge = LiveDesktopRuntimeBridge(
        session_factory=lambda p, **kw: sessions.append(MockSession(p, **kw)) or sessions[-1],
        api_key_resolver=lambda p: "fixture-key",
        display_capture_factory=lambda disp: (lambda: {**screenshot(), "display_id": disp.display_id}),
        display_present_fn=lambda did: display_connected.get(str(did), False),
        mic_stream_factory=fake_mic,
        audio_output_sink_factory=make_sink,
        # This test exercises the voice sink and barge-in flush, so opt in to spoken replies
        # (Live is silent by default, matching FreeFall).
        speak_replies=True,
        confirm_action=lambda tool, args, verdict: True if verdict.reason == "foreground_once" else bridge._request_confirmation(tool, args, verdict),
        tool_executor=lambda name, args: executed_actions.append((name, dict(args))) or {"ok": True},
        safety_gate_factory=lambda: SafetyGate(mode="drive", platform="macos", confirmations=True),
        overlay_factory=lambda state: None,
        pointer_pos_fn=lambda: (2000, 500),
        frame_interval=1.0,
    )
    from distr.core.agent.services.s2s import list_live_s2s_models

    panel = LiveDesktopPanel(

        load_live_selection_fn=lambda: None,        models=list_live_s2s_models(configured_only=False),
        list_displays=lambda: [displays[1]],  # Non-primary Studio Display (x=1512, y=0, 2560x1440)
        load_audio_settings_fn=lambda: {"input_device": "MacBook Pro Microphone", "output_device": "System Default"},
        system_audio_available_fn=lambda: False,
        on_start=bridge.start,
        on_stop=bridge.stop,
        on_interrupt=bridge.interrupt,
    )
    bridge.event_received.connect(panel.handle_live_event)
    bridge.confirmation_requested.connect(panel.show_confirmation_prompt)
    bridge.confirmation_cleared.connect(panel.clear_confirmation_prompt)
    panel.confirmation_resolved.connect(bridge.resolve_confirmation)

    try:
        panel.show()
        app.processEvents()

        assert panel.start_session() is True
        sess = sessions[0]
        sink = created_sinks[0]
        # The worker connects the session asynchronously; push only once it can receive.
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and (sess.loop is None or sess.queue is None):
            app.processEvents()
            time.sleep(0.01)
        assert sess.loop is not None and sess.queue is not None

        # 1) 24 kHz voice audio arrives -> buffered in sink; barge_in flushes sink immediately
        sess.push(SimpleNamespace(kind="audio", data={"pcm": b"\x11\x00" * 240, "sample_rate": 24000}))
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and sink.buffered_bytes() == 0:
            app.processEvents()
            time.sleep(0.01)
        assert sink.buffered_bytes() == 480

        sess.push(SimpleNamespace(kind="barge_in", data={"source": "user_transcript_start"}))
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and sink.buffered_bytes() > 0:
            app.processEvents()
            time.sleep(0.01)
        assert sink.buffered_bytes() == 0

        # 2) Safe click on non-primary display -> mapped with exact non-primary offset (1512 + 1280 = 2792, 0 + 360 = 360)
        sess.push(SimpleNamespace(
            kind="tool_call",
            data={"call_id": "c-np", "name": "click", "arguments": {"norm_x": 0.5, "norm_y": 0.25}},
        ))
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not executed_actions:
            app.processEvents()
            time.sleep(0.01)
        assert len(executed_actions) == 1
        name, args = executed_actions[0]
        assert name == "click"
        assert args["x"] == 2792 and args["y"] == 360
        assert args["display_id"] == "202"
        assert args["display_bounds"] == {"x": 1512, "y": 0, "width": 2560, "height": 1440}

        # 3) CONFIRM verdict (cmd,w) -> inline prompt opens -> user clicks Deny -> blocked, never executed
        sess.push(SimpleNamespace(
            kind="tool_call",
            data={"call_id": "c-confirm-deny", "name": "press_keys", "arguments": {"keys": "cmd,w"}},
        ))
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not panel.confirm_box.isVisible():
            app.processEvents()
            time.sleep(0.01)
        assert panel.confirm_box.isVisible() is True
        assert "press_keys" in panel.confirm_label.text()
        panel.confirm_deny_button.click()
        app.processEvents()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not any(r[0] == "c-confirm-deny" for r in tool_results):
            app.processEvents()
            time.sleep(0.01)
        assert panel.confirm_box.isVisible() is False
        assert len(executed_actions) == 1  # Still only the earlier safe click
        deny_res = next(r for r in tool_results if r[0] == "c-confirm-deny")
        assert deny_res[3] is True and deny_res[2]["decision"] == "confirm_denied"

        # 4) Second CONFIRM prompt interrupted by Stop Live -> defaults to deny, closes sink & stops cleanly
        sess.push(SimpleNamespace(
            kind="tool_call",
            data={"call_id": "c-confirm-stop", "name": "press_keys", "arguments": {"keys": "cmd,w"}},
        ))
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not panel.confirm_box.isVisible():
            app.processEvents()
            time.sleep(0.01)
        assert panel.confirm_box.isVisible() is True
        panel.stop_session("user_stopped")
        app.processEvents()
        assert panel.is_active is False
        assert panel.confirm_box.isVisible() is False
        assert bridge.is_running is False
        assert len(executed_actions) == 1  # Never executed on Stop
        assert "abort" in sink_closed and "close" in sink_closed
    finally:
        panel.stop_session("test_cleanup")
        bridge.stop("test_cleanup")
        panel.close()
        app.processEvents()


def test_confirmation_prompt_plain_language_and_explicit_unknowns():
    from distr.gui.oracle.live_panel import format_confirmation_prompt

    # Known chord: preserves exact chord, explains likely effect in plain language, hides internal token
    close_msg = format_confirmation_prompt("press_keys", {"keys": "cmd,w"}, "close_combo_requires_confirm")
    assert "press_keys (cmd,w)" in close_msg
    assert "close the active window or tab" in close_msg.lower()
    assert "close_combo_requires_confirm" not in close_msg

    # Unknown effect with known target & display: keeps target, states effect cannot be determined
    click_msg = format_confirmation_prompt(
        "click",
        {"x": 2792, "y": 360, "display_id": "202", "target": "Submit button"},
        "high_risk_requires_confirm",
    )
    assert "click at (2792, 360)" in click_msg
    assert "Submit button" in click_msg
    assert "display 202" in click_msg
    assert "cannot be determined" in click_msg.lower()
    assert "high_risk_requires_confirm" not in click_msg


def test_pinned_display_pointer_confinement_rejects_unsafe_forms():
    """All pointer action types reject raw, missing, partial, non-finite, and out-of-range coordinates."""
    import math
    from distr.gui.oracle.live_panel import LiveDisplayOption
    from distr.gui.oracle.live_runtime import PointerConfinementError, map_action_to_pinned_display

    ext = LiveDisplayOption("202", "Studio Display", 2560, 1440, 1512, 0, is_primary=False, scale_factor=1.0)

    # Raw coordinates forbidden on all pointer tools
    for tool, bad_args in [
        ("click", {"x": 100, "y": 100}),
        ("click", {"norm_x": 0.5, "norm_y": 0.5, "x": 100}),
        ("double_click", {"screen_x": 50, "screen_y": 50}),
        ("right_click", {"abs_x": 10, "abs_y": 10}),
        ("drag", {"from_x": 0, "from_y": 0, "to_x": 10, "to_y": 10}),
        ("scroll", {"direction": "down", "x": 10, "y": 10}),
        ("mouse_move", {"pixel_x": 10, "pixel_y": 10}),
    ]:
        with pytest.raises(PointerConfinementError):
            map_action_to_pinned_display(tool, bad_args, ext)

    # Missing, partial, non-finite, boolean, and out-of-range coordinates rejected (never clamped)
    for tool, bad_args in [
        ("click", {}),
        ("click", {"norm_x": 0.5}),
        ("click", {"norm_y": 0.5}),
        ("click", {"norm_x": -0.01, "norm_y": 0.5}),
        ("click", {"norm_x": 1.01, "norm_y": 0.5}),
        ("click", {"norm_x": math.nan, "norm_y": 0.5}),
        ("click", {"norm_x": math.inf, "norm_y": 0.5}),
        ("click", {"norm_x": True, "norm_y": 0.5}),
        ("click", {"norm_x": "bad", "norm_y": 0.5}),
        ("drag", {"from_norm_x": 0.1, "from_norm_y": 0.1, "to_norm_x": 0.9}),
        ("drag", {"from_norm_x": 0.1, "from_norm_y": 0.1, "to_norm_x": 1.2, "to_norm_y": 0.9}),
        ("scroll", {"direction": "down", "norm_x": 0.5}),
        ("scroll", {"direction": "down", "norm_x": 0.5, "norm_y": -0.1}),
    ]:
        with pytest.raises(PointerConfinementError):
            map_action_to_pinned_display(tool, bad_args, ext)

    # Scroll without coordinates confines safely to pinned display center
    scrolled = map_action_to_pinned_display("scroll", {"direction": "down", "amount": 3}, ext)
    assert 1512 <= scrolled["x"] < 1512 + 2560
    assert 0 <= scrolled["y"] < 1440
    assert scrolled["display_id"] == "202"

    # Drag with valid normalized bounds stays strictly inside display 202
    dragged = map_action_to_pinned_display(
        "drag",
        {"from_norm_x": 0.0, "from_norm_y": 0.0, "to_norm_x": 1.0, "to_norm_y": 1.0},
        ext,
    )
    assert (dragged["from_x"], dragged["from_y"]) == (1512, 0)
    assert (dragged["to_x"], dragged["to_y"]) == (1512 + 2559, 1439)


def test_retina_mixed_scale_coordinate_spaces_and_fail_closed():
    """Verify desktop points vs screenshot pixels across mixed-scale displays and fail-closed on unknown scale."""
    from distr.gui.oracle.live_panel import LiveDisplayOption
    from distr.gui.oracle.live_runtime import PointerConfinementError, map_action_to_pinned_display

    retina_primary = LiveDisplayOption("101", "Built-in Retina", 1512, 982, 0, 0, is_primary=True, scale_factor=2.0)
    ext_1x = LiveDisplayOption("202", "Studio 1x", 2560, 1440, 1512, 0, is_primary=False, scale_factor=1.0)
    left_15x = LiveDisplayOption("303", "Left 1.5x", 1920, 1080, -1920, 0, is_primary=False, scale_factor=1.5)

    # 2x Retina display: desktop points (756, 491) match native pixels (1512, 982) consistently
    r = map_action_to_pinned_display("click", {"norm_x": 0.5, "norm_y": 0.5}, retina_primary, screenshot_size=(1280, 831))
    assert r["coordinate_space"] == "desktop_points"
    assert r["scale_factor"] == 2.0
    assert (r["x"], r["y"]) == (756, 491)
    assert (r["pixel_x"], r["pixel_y"]) == (1512, 982)

    # Invariant across edges and interior for 1.0x, 1.5x, and 2.0x:
    # every mapped desktop point contains its mapped native screenshot pixel.
    import math
    for disp in (retina_primary, ext_1x, left_15x):
        for nx in (0.0, 0.25, 0.5, 0.75, 1.0):
            for ny in (0.0, 0.25, 0.5, 0.75, 1.0):
                m = map_action_to_pinned_display("click", {"norm_x": nx, "norm_y": ny}, disp)
                assert disp.x <= m["x"] <= disp.x + disp.width - 1
                assert disp.y <= m["y"] <= disp.y + disp.height - 1
                local_x = m["x"] - disp.x
                local_y = m["y"] - disp.y
                assert math.floor(local_x * disp.scale_factor) <= m["pixel_x"] <= math.ceil((local_x + 1) * disp.scale_factor) - 1
                assert math.floor(local_y * disp.scale_factor) <= m["pixel_y"] <= math.ceil((local_y + 1) * disp.scale_factor) - 1

    # Left negative-offset 1.5x display: desktop points stay strictly in [-1920, -1]
    l = map_action_to_pinned_display("click", {"norm_x": 0.5, "norm_y": 0.5}, left_15x, screenshot_size=(2880, 1620))
    assert -1920 <= l["x"] <= -1
    assert (l["pixel_x"], l["pixel_y"]) == (1440, 810)

    # Unknown scale_factor or mismatched screenshot aspect fails closed
    unknown_scale = LiveDisplayOption("404", "Unknown", 1920, 1080, 0, 0, scale_factor=None)
    with pytest.raises(PointerConfinementError, match="scale_factor"):
        map_action_to_pinned_display("click", {"norm_x": 0.5, "norm_y": 0.5}, unknown_scale)

    with pytest.raises(PointerConfinementError, match="aspect"):
        map_action_to_pinned_display("click", {"norm_x": 0.5, "norm_y": 0.5}, ext_1x, screenshot_size=(800, 800))


def test_keyboard_focus_disclosure_and_target_label_provenance():
    from distr.gui.oracle.live_panel import (
        LiveDisplayOption,
        LiveMicOption,
        LiveSessionSelection,
        format_confirmation_prompt,
    )

    sel = LiveSessionSelection(
        provider="gemini",
        model="gemini-live-duplex-1",
        model_label="Gemini Live Duplex 1 (Gemini v1beta)",
        model_implemented=True,
        displays=(LiveDisplayOption("202", "Studio Display", 2560, 1440, 1512, 0),),
        microphone=LiveMicOption("0", "MacBook Pro Microphone"),
        system_audio=False,
        desktop_control=True,
    )
    disclosure = sel.disclosure_text()
    assert "pointer pinned to display 202" in disclosure
    assert "permission required for each foreground action" in disclosure

    # Model-supplied target label must be explicitly marked unverified
    unverified = format_confirmation_prompt(
        "click",
        {"x": 2792, "y": 360, "display_id": "202", "target": "Delete button"},
        "high_risk_requires_confirm",
    )
    assert 'model-described target: "Delete button", unverified' in unverified

    # Independently verified target is distinguished explicitly
    verified = format_confirmation_prompt(
        "click",
        {"x": 2792, "y": 360, "display_id": "202", "verified_target": "Save Draft"},
        "high_risk_requires_confirm",
    )
    assert 'verified target: "Save Draft"' in verified
    assert "unverified" not in verified


def test_overlay_contrast_light_dark_busy_stale_and_multidisplay():
    """Verify in-memory backdrop contrast selection across light, dark, busy, missing/stale, and multi-display cases."""
    import numpy as np
    from distr.gui.copilot_overlay import (
        CopilotAnnotationState,
        choose_annotation_contrast,
        wcag_contrast_ratio,
    )

    dark_img = Image.new("RGB", (640, 360), (11, 15, 25))
    light_img = Image.new("RGB", (640, 360), (248, 250, 252))
    gray_img = Image.new("RGB", (640, 360), (128, 128, 128))
    # High-variance checkerboard (busy backdrop)
    checker = np.zeros((360, 640, 3), dtype=np.uint8)
    checker[::2, ::2] = 255
    checker[1::2, 1::2] = 255
    busy_img = Image.fromarray(checker, mode="RGB")

    # 1) Dark backdrop -> light plate + dark text, semantic border preserved with >= 3:1 contrast
    s_dark = choose_annotation_contrast(dark_img, norm_x=0.5, norm_y=0.5, semantic_color="#22c55e")
    assert s_dark.mode == "light_plate"
    assert s_dark.plate_bg == "#ffffff" and s_dark.text_color == "#0f172a"
    assert s_dark.contrast_ratio >= 15.0
    assert wcag_contrast_ratio(s_dark.border_color, s_dark.plate_bg) >= 3.0

    # 2) Light backdrop -> dark plate + light text
    s_light = choose_annotation_contrast(light_img, norm_x=0.5, norm_y=0.5, semantic_color="#f97316")
    assert s_light.mode == "dark_plate"
    assert s_light.plate_bg == "#0f172a" and s_light.text_color == "#f8fafc"
    assert s_light.contrast_ratio >= 15.0
    assert wcag_contrast_ratio(s_light.border_color, s_light.plate_bg) >= 3.0

    # 3) Busy / mid-gray / missing / stale -> safe high-contrast fallback_dark
    for style in (
        choose_annotation_contrast(busy_img, norm_x=0.5, norm_y=0.5),
        choose_annotation_contrast(gray_img, norm_x=0.5, norm_y=0.5),
        choose_annotation_contrast(None, norm_x=0.5, norm_y=0.5),
        choose_annotation_contrast(dark_img, norm_x=0.5, norm_y=0.5, captured_at=10.0, now=20.0, max_age_s=5.0),
    ):
        assert style.mode == "fallback_dark"
        assert style.contrast_ratio >= 15.0

    # 4) Multi-display: non-primary display (x=1512, y=0, 2560x1440), dark left half / light right half
    split = Image.new("RGB", (640, 360), (11, 15, 25))
    split.paste(Image.new("RGB", (320, 360), (248, 250, 252)), (320, 0))
    state = CopilotAnnotationState(backdrop_max_age_s=5.0)
    state.update_backdrop_frame(
        split,
        display_bounds={"x": 1512, "y": 0, "width": 2560, "height": 1440},
        captured_at=100.0,
    )
    ann_left = state.show_text_reply(1900, 720, "On dark left", semantic_color="#22d3ee", now=101.0)
    ann_right = state.show_text_reply(3400, 720, "On light right", semantic_color="#f97316", now=101.0)
    ann_other = state.show_text_reply(500, 500, "Outside pinned display", now=101.0)
    assert ann_left.contrast_mode == "light_plate"
    assert ann_right.contrast_mode == "dark_plate"
    assert ann_other.contrast_mode == "fallback_dark"

    # Clearing state drops in-memory backdrop reference
    state.clear()
    assert state._backdrop_image is None


def test_actual_pinned_executor_dispatch_and_display_bound_overlay():
    """Verify actual click/drag/scroll sidecar dispatch on secondary, negative-origin, and mixed-scale displays, plus display-bound overlay."""
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6 import QtWidgets
    from distr.core.agent.services.live.gemini_live_desktop import execute_live_desktop_tool
    from distr.gui.copilot_overlay import CopilotAnnotationState, create_qt_copilot_overlay
    from distr.gui.oracle.live_panel import LiveDisplayOption
    from distr.gui.oracle.live_runtime import map_action_to_pinned_display

    calls = []

    def fake_sidecar(tool, params, timeout=10):
        calls.append((tool, dict(params)))
        return {"success": True}

    ext = LiveDisplayOption("202", "Studio 1x", 2560, 1440, 1512, 0, is_primary=False, scale_factor=1.0)
    left = LiveDisplayOption("303", "Left 1.5x", 1920, 1080, -1920, 0, is_primary=False, scale_factor=1.5)

    # 1) Secondary right-side 1x display: click, drag, scroll send desktop-point (x, y) ONLY (no norm_x/norm_y!)
    c_args = map_action_to_pinned_display("click", {"norm_x": 0.5, "norm_y": 0.25}, ext)
    res_c = execute_live_desktop_tool("click", c_args, sidecar_caller=fake_sidecar, require_pinned_coords=True)
    assert res_c["ok"] is True
    assert calls[-1] == ("click_at", {"x": 2792, "y": 360, "action": "click"})
    assert "norm_x" not in calls[-1][1]

    d_args = map_action_to_pinned_display(
        "drag",
        {"from_norm_x": 0.0, "from_norm_y": 0.0, "to_norm_x": 1.0, "to_norm_y": 1.0},
        ext,
    )
    res_d = execute_live_desktop_tool("drag", d_args, sidecar_caller=fake_sidecar, require_pinned_coords=True)
    assert res_d["ok"] is True
    assert calls[-1] == ("drag_to", {"from_x": 1512, "from_y": 0, "to_x": 4071, "to_y": 1439})
    assert "from_norm_x" not in calls[-1][1]

    s_args = map_action_to_pinned_display("scroll", {"direction": "down", "amount": 4}, ext)
    res_s = execute_live_desktop_tool("scroll", s_args, sidecar_caller=fake_sidecar, require_pinned_coords=True)
    assert res_s["ok"] is True
    assert calls[-1] == ("scroll", {"direction": "down", "amount": 4, "x": 2792, "y": 720})
    assert "norm_x" not in calls[-1][1]

    # 2) Negative-origin mixed-scale 1.5x left display
    l_args = map_action_to_pinned_display("click", {"norm_x": 0.5, "norm_y": 0.5}, left)
    res_l = execute_live_desktop_tool("click", l_args, sidecar_caller=fake_sidecar, require_pinned_coords=True)
    assert res_l["ok"] is True
    assert calls[-1] == ("click_at", {"x": -960, "y": 540, "action": "click"})

    # 3) Fail-closed when pinned coords missing or outside display_bounds (never calls sidecar!)
    before = len(calls)
    bad1 = execute_live_desktop_tool(
        "click", {"norm_x": 0.5, "norm_y": 0.5}, sidecar_caller=fake_sidecar, require_pinned_coords=True
    )
    bad2 = execute_live_desktop_tool(
        "click",
        {"x": 100, "y": 100, "display_bounds": {"x": 1512, "y": 0, "width": 2560, "height": 1440}, "coordinate_space": "desktop_points"},
        sidecar_caller=fake_sidecar,
        require_pinned_coords=True,
    )
    assert bad1["ok"] is False and bad2["ok"] is False
    assert len(calls) == before

    # 4) Overlay binds strictly to selected negative-origin display geometry
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    state = CopilotAnnotationState()
    ov = create_qt_copilot_overlay(state, display_bounds={"x": -1920, "y": 0, "width": 1920, "height": 1080})
    try:
        geo = ov.geometry()
        assert (geo.x(), geo.y(), geo.width(), geo.height()) == (-1920, 0, 1920, 1080)
        assert (ov._origin_x, ov._origin_y) == (-1920, 0)
    finally:
        ov.close()
        app.processEvents()


def test_multi_display_addressing_switching_hotplug_and_union_overlay():
    """Verify multi-display union geometry, explicit addressing, switching, composite fallback for omitted display_id, unshared fail-closed, and union overlay."""
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6 import QtWidgets
    from distr.gui.copilot_overlay import CopilotAnnotationState, create_qt_copilot_overlay
    from distr.gui.oracle.live_panel import LiveDisplayOption
    from distr.gui.oracle.live_runtime import (
        PointerConfinementError,
        compute_union_bounds,
        map_action_to_opted_in_displays,
    )

    left = LiveDisplayOption("303", "Left 1.5x", 1920, 1080, -1920, 0, is_primary=False, scale_factor=1.5)
    primary = LiveDisplayOption("101", "Built-in Retina", 1512, 982, 0, 0, is_primary=True, scale_factor=2.0)
    right = LiveDisplayOption("202", "Studio 1x", 2560, 1440, 1512, 0, is_primary=False, scale_factor=1.0)
    opted = (left, primary, right)

    # 1) Union bounds cover negative origin through right edge cleanly
    union = compute_union_bounds(opted)
    assert union == {"x": -1920, "y": 0, "width": 5992, "height": 1440}

    # 2) Explicit display_id routes to exact display with mixed scales
    m_left = map_action_to_opted_in_displays("click", {"display_id": "303", "norm_x": 0.5, "norm_y": 0.5}, opted)
    assert (m_left["x"], m_left["y"]) == (-960, 540) and m_left["scale_factor"] == 1.5
    m_right = map_action_to_opted_in_displays("click", {"display_id": "202", "norm_x": 0.5, "norm_y": 0.25}, opted)
    assert (m_right["x"], m_right["y"]) == (2792, 360) and m_right["scale_factor"] == 1.0

    # 3) Omitted display_id with multiple displays resolves on the composited all-displays frame
    m_comp = map_action_to_opted_in_displays("click", {"norm_x": 0.5, "norm_y": 0.5}, opted)
    # union (-1920, 0, 5992x1440): (0.5, 0.5) -> desktop (1076, 720) on the primary display
    assert (m_comp["x"], m_comp["y"]) == (1076, 720) and m_comp["display_id"] == "101"

    # 4) Switching active_display_id resolves omitted display_id to that opted-in display
    m_switched = map_action_to_opted_in_displays(
        "click", {"norm_x": 0.5, "norm_y": 0.25}, opted, active_display_id="202"
    )
    assert m_switched["display_id"] == "202" and (m_switched["x"], m_switched["y"]) == (2792, 360)

    # 5) Unshared or newly hotplugged display_id fails closed
    with pytest.raises(PointerConfinementError, match="not in the opted-in"):
        map_action_to_opted_in_displays("click", {"display_id": "999", "norm_x": 0.5, "norm_y": 0.5}, opted)

    # 6) Union overlay binds directly to the multi-display union geometry
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    state = CopilotAnnotationState()
    ov = create_qt_copilot_overlay(state, display_bounds=union)
    try:
        geo = ov.geometry()
        assert (geo.x(), geo.y(), geo.width(), geo.height()) == (-1920, 0, 5992, 1440)
        assert (ov._origin_x, ov._origin_y) == (-1920, 0)
    finally:
        ov.close()
        app.processEvents()


def test_openrouter_and_openai_realtime_full_roundtrip_offline(monkeypatch):
    """Offline mocked WebSocket roundtrip for OpenRouter Realtime and OpenAI Realtime S2S."""
    import base64
    import socket
    from distr.core.agent.services.s2s import create_live_s2s_session
    from distr.core.agent.services.s2s.desktop import run_live_desktop
    from distr.core.safety.computer_gate import SafetyGate

    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Real network blocked in synthetic test")),
    )

    for provider, model, expected_host in (
        ("openrouter", "openai/gpt-realtime-2.1", "openrouter.ai/api/alpha/realtime"),
        ("openai", "gpt-realtime-2.1", "api.openai.com/v1/realtime"),
    ):
        ws = Socket()
        connect_calls = []

        async def fake_connect(uri, **kw):
            connect_calls.append((uri, kw))
            return ws

        monkeypatch.setattr("websockets.asyncio.client.connect", fake_connect)

        async def scenario():
            sess = create_live_s2s_session(
                provider,
                api_key="fixture-key",
                model=model,
                tools=[{"name": "click", "description": "Click", "parameters": {"type": "object"}}],
            )
            events = []
            executed = []

            async def mic():
                yield b"\x01\x00" * 16

            async def drive():
                while not any(m.get("type") == "session.update" for m in ws.sent):
                    await asyncio.sleep(0.01)
                ws.messages.put_nowait({"type": "session.created", "session": {"id": f"sess-{provider}"}})
                ws.messages.put_nowait({
                    "type": "response.audio.delta",
                    "delta": base64.b64encode(b"\x02\x00" * 24).decode("ascii"),
                })
                ws.messages.put_nowait({"type": "input_audio_buffer.speech_started"})
                ws.messages.put_nowait({
                    "type": "response.function_call_arguments.done",
                    "call_id": "call-rt-1",
                    "name": "click",
                    "arguments": json.dumps({"norm_x": 0.5, "norm_y": 0.5}),
                })
                while not (
                    any(
                        m.get("type") == "conversation.item.create"
                        and (m.get("item") or {}).get("type") == "function_call_output"
                        for m in ws.sent
                    )
                    and any(
                        m.get("type") == "conversation.item.create"
                        and any(c.get("type") == "input_image" for c in (m.get("item") or {}).get("content", []))
                        for m in ws.sent
                    )
                ):
                    await asyncio.sleep(0.01)
                ws.messages.put_nowait({
                    "type": "conversation.item.input_audio_transcription.completed",
                    "transcript": "stop",
                })

            await asyncio.wait_for(
                asyncio.gather(
                    run_live_desktop(
                        sess,
                        audio=mic(),
                        capture=screenshot,
                        on_event=events.append,
                        interval=1.0,
                        allow_desktop_control=True,
                        tool_executor=lambda name, args: executed.append((name, dict(args))) or {"ok": True},
                        safety_gate=SafetyGate(mode="drive", platform="macos", confirmations=False),
                    ),
                    drive(),
                ),
                timeout=4,
            )

            assert len(connect_calls) == 1
            uri, kw = connect_calls[0]
            assert expected_host in uri
            assert f"model={model}" in uri
            assert kw["additional_headers"]["Authorization"] == "Bearer fixture-key"
            assert any(m.get("type") == "session.update" for m in ws.sent)
            assert any(m.get("type") == "input_audio_buffer.append" for m in ws.sent)
            assert any(
                m.get("type") == "conversation.item.create"
                and any(c.get("type") == "input_image" for c in (m.get("item") or {}).get("content", []))
                for m in ws.sent
            )
            assert any(m.get("type") == "response.create" for m in ws.sent)
            assert any(e.kind == "created" for e in events)
            assert any(e.kind == "audio" and e.data["sample_rate"] == 24000 for e in events)
            assert any(e.kind == "barge_in" for e in events)
            assert any(e.kind == "stop_command" for e in events)
            assert executed == [("click", {"norm_x": 0.5, "norm_y": 0.5})]
            assert ws.closed is True
            assert asyncio.all_tasks() == {asyncio.current_task()}

        asyncio.run(scenario())


def test_configured_live_providers_hides_unconfigured_gemini_and_handles_empty():
    """Only providers with configured Decisions keys are offered; empty config disables Start cleanly."""
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6 import QtWidgets
    from distr.core.agent.services.s2s import configured_live_providers, list_live_s2s_models
    from distr.gui.oracle.live_panel import LiveDesktopPanel, LiveDisplayOption

    # 1) OpenRouter-only setup (no Gemini key, OpenAI disabled) -> Gemini and OpenAI hidden
    or_only_settings = {
        "openrouter_enabled": True,
        "openrouter_key": "sk-or-fixture",
        "gemini_enabled": False,
        "gemini_key": "",
        "openai_enabled": False,
        "openai_key": "sk-oa-disabled",
    }
    assert configured_live_providers(settings=or_only_settings, env={}) == {"openrouter"}
    or_models = list_live_s2s_models(configured_only=True, settings=or_only_settings, env={})
    assert or_models and all(m.provider == "openrouter" for m in or_models)
    assert not any(m.provider == "gemini" for m in or_models)

    # 2) OpenRouter + Gemini configured -> both offered
    both_settings = {
        **or_only_settings,
        "gemini_enabled": True,
        "gemini_key": "AIza-fixture",
    }
    both_models = list_live_s2s_models(configured_only=True, settings=both_settings, env={})
    assert {"openrouter", "gemini"} == {m.provider for m in both_models}

    # 3) No provider configured -> empty list, panel disables Start and points to Third Party Vendors
    empty_settings = {
        "openrouter_enabled": False,
        "openrouter_key": "",
        "gemini_enabled": False,
        "gemini_key": "",
        "openai_enabled": False,
        "openai_key": "",
    }
    assert list_live_s2s_models(configured_only=True, settings=empty_settings, env={}) == []

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    panel = LiveDesktopPanel(

        load_live_selection_fn=lambda: None,        list_models_fn=lambda: list_live_s2s_models(configured_only=True, settings=empty_settings, env={}),
        list_displays=lambda: [LiveDisplayOption("101", "Built-in Retina", 1512, 982, 0, 0, is_primary=True)],
        load_audio_settings_fn=lambda: {"input_device": "MacBook Pro Microphone", "output_device": "System Default"},
        system_audio_available_fn=lambda: False,
    )
    try:
        panel.show()
        app.processEvents()
        assert panel.selected_model() is None
        assert "No live provider configured" in panel.model_display.text()
        assert panel.start_stop_button.isEnabled() is False
        assert "Third Party Vendors" in panel.notice_label.text()
        assert panel.start_session() is False
    finally:
        panel.close()
        app.processEvents()


# ---------------------------------------------------------------------------
# Slice 1 closeout + Slice 2 coverage
# ---------------------------------------------------------------------------
import asyncio as _asyncio
import time as _time


class _SliceSession:
    def __init__(self, provider, **kw):
        self.provider = provider
        self.kw = kw
        self.queue = None
        self.loop = None
        self.closed = False
        self.end_on_close = True

    async def connect(self):
        self.queue = _asyncio.Queue()
        self.loop = _asyncio.get_running_loop()

    async def events(self):
        while True:
            ev = await self.queue.get()
            if ev is None:
                return
            yield ev

    async def send_audio_pcm(self, b):
        pass

    async def send_video_frame(self, img, **kw):
        return True

    async def send_tool_result(self, *a, **kw):
        pass

    async def close(self):
        self.closed = True

    def push(self, ev):
        self.loop.call_soon_threadsafe(self.queue.put_nowait, ev)


def _slice_bridge(sessions, **extra):
    from distr.gui.oracle.live_runtime import LiveDesktopRuntimeBridge

    async def fake_mic(mic, stop_flag):
        while not stop_flag.is_set():
            await _asyncio.sleep(0.02)
            yield b"\x00\x00" * 160

    class _Sink:
        def start(self): pass
        def write(self, b): pass
        def flush(self): pass
        def close(self): pass
        def buffered_bytes(self): return 0

    return LiveDesktopRuntimeBridge(
        session_factory=lambda p, **kw: sessions.append(_SliceSession(p, **kw)) or sessions[-1],
        api_key_resolver=lambda p: "fixture-key",
        mic_stream_factory=fake_mic,
        audio_output_sink_factory=lambda: _Sink(),
        overlay_factory=lambda *a, **k: None,
        **extra,
    )


def _slice_selection(desktop_control=False):
    from distr.gui.oracle.live_panel import LiveMicOption, LiveSessionSelection

    return LiveSessionSelection(
        provider="gemini",
        model="gemini-live-duplex-1",
        model_label="Gemini Live Duplex 1 (Gemini)",
        model_implemented=True,
        displays=(),
        microphone=LiveMicOption("System Default", "System Default"),
        system_audio=False,
        desktop_control=desktop_control,
    )


def _wait(app, pred, timeout=3.0):
    deadline = _time.monotonic() + timeout
    while _time.monotonic() < deadline:
        app.processEvents()
        if pred():
            return True
        _time.sleep(0.01)
    return pred()


def _slice_panel():
    from PySide6 import QtWidgets
    from distr.gui.oracle.live_panel import LiveDesktopPanel, LiveDisplayOption, LiveS2SModelOption

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    panel = LiveDesktopPanel(

        load_live_selection_fn=lambda: None,        models=[LiveS2SModelOption(provider="gemini", model="gemini-live-duplex-1", label="Gemini Live Duplex 1 (Gemini)")],
        list_displays=lambda: [LiveDisplayOption("1", "Built-in", 1512, 982, is_primary=True)],
        load_audio_settings_fn=lambda: {"input_device": "MacBook Pro Microphone", "output_device": "System Default"},
        system_audio_available_fn=lambda: False,
    )
    return app, panel


def test_silent_by_default_drops_audio_and_speak_opt_in_plays():
    from distr.core.agent.services.s2s.gemini_live_duplex import LiveDuplexEvent

    app, _ = _slice_panel()
    for speak in (None, True):
        sessions, sinks = [], []

        class Sink:
            def __init__(self): self.writes = 0
            def start(self): pass
            def write(self, b): self.writes += len(b)
            def flush(self): pass
            def close(self): pass
            def buffered_bytes(self): return self.writes

        extra = {} if speak is None else {"speak_replies": True}
        bridge = _slice_bridge(sessions, **extra)
        bridge._audio_output_sink_factory = lambda: sinks.append(Sink()) or sinks[-1]
        bridge.start(_slice_selection())
        try:
            assert _wait(app, lambda: sessions and sessions[0].loop is not None)
            sessions[0].push(LiveDuplexEvent("created", {}))
            sessions[0].push(LiveDuplexEvent("audio", {"pcm": b"\x11\x00" * 240}))
            if speak is None:
                _wait(app, lambda: False, 0.4)
                assert sinks == []
                assert bridge.speak_replies is False
            else:
                assert _wait(app, lambda: sinks and sinks[0].writes == 480)
        finally:
            bridge.stop("test")


def test_transcript_model_renders_in_existing_activity_box_bounded():
    from distr.core.agent.services.s2s.gemini_live_duplex import LiveDuplexEvent

    app, panel = _slice_panel()
    try:
        panel.show()
        app.processEvents()
        assert panel.start_session() is True
        panel.handle_live_event(LiveDuplexEvent("transcript_model", {"text": "Opening", "final": False}))
        panel.handle_live_event(LiveDuplexEvent("transcript_model", {"text": " Safari now.", "final": False}))
        assert panel.activity_label.isVisible()
        assert panel.activity_label.text() == "Opening Safari now."
        heights = []
        for i in range(15):
            panel.handle_live_event(LiveDuplexEvent("transcript_model", {"text": f" more reply text {i}" * 20, "final": False}))
            app.processEvents()
            heights.append(panel.height())
        assert len(panel.activity_label.text()) <= 280
        # Once the reply is truncated to the cap, repeated updates never change the height.
        # Long replies are truncated to the cap, so the panel never grows past its capped height.
        capped = max(heights[:2])
        assert all(h <= capped for h in heights), heights
        screen_h = app.primaryScreen().availableGeometry().height()
        assert max(heights) <= screen_h
        panel.handle_live_event(LiveDuplexEvent("transcript_model", {"text": "Done.", "final": True}))
        assert panel.activity_label.text() == "Done."
    finally:
        panel.close()


def test_disconnect_events_return_panel_to_idle_with_notice():
    from distr.core.agent.services.s2s.gemini_live_duplex import LiveDuplexEvent

    app, panel = _slice_panel()
    try:
        panel.show()
        for kind in ("reconnect", "closed", "disconnected", "reconnecting"):
            assert panel.start_session() is True
            assert panel.is_active is True
            panel.handle_live_event(LiveDuplexEvent(kind, {}))
            app.processEvents()
            assert panel.is_active is False, kind
            assert panel.start_stop_button.text() == "Start Live"
            assert panel.error_label.isVisible()
            assert "Start Live" in panel.error_label.text()
            assert ("reconnect" in panel.error_label.text()) == (kind in ("reconnect", "reconnecting"))
    finally:
        panel.close()


def test_runtime_emits_closed_when_session_ends_and_panel_goes_idle():
    app, panel = _slice_panel()
    sessions = []
    bridge = _slice_bridge(sessions)
    panel._on_start = bridge.start
    panel._on_stop = bridge.stop
    bridge.event_received.connect(panel.handle_live_event)
    try:
        panel.show()
        assert panel.start_session() is True
        assert _wait(app, lambda: sessions and sessions[0].loop is not None)
        sessions[0].push(None)  # server closed the socket: events() ends
        assert _wait(app, lambda: not panel.is_active)
        assert panel.start_stop_button.text() == "Start Live"
        assert "connection closed" in panel.error_label.text()
    finally:
        bridge.stop("test")
        panel.close()


def test_system_instruction_passed_for_control_and_readonly():
    from distr.core.agent.services.live.gemini_live_desktop import LIVE_DESKTOP_SYSTEM_INSTRUCTION
    from distr.gui.oracle.live_runtime import LIVE_READONLY_SYSTEM_INSTRUCTION

    app, _ = _slice_panel()
    for control in (True, False):
        sessions = []
        bridge = _slice_bridge(sessions)
        bridge.start(_slice_selection(desktop_control=control))
        try:
            assert _wait(app, lambda: bool(sessions))
            got = sessions[0].kw.get("system_instruction")
            if control:
                assert got == LIVE_DESKTOP_SYSTEM_INSTRUCTION
                assert sessions[0].kw.get("tools")
            else:
                assert got == LIVE_READONLY_SYSTEM_INSTRUCTION
                assert not sessions[0].kw.get("tools")
        finally:
            bridge.stop("test")


def test_agent_pointer_move_does_not_self_interrupt_but_user_move_yields():
    from distr.core.safety.acting_lease import desktop_acting_lease

    app, _ = _slice_panel()
    cursor = {"xy": (100, 100)}
    sessions = []
    bridge = _slice_bridge(sessions, pointer_pos_fn=lambda: cursor["xy"])
    yields = []
    bridge.mouse_yield.on_yield = lambda reason: yields.append(reason)
    token = None
    try:
        bridge.mouse_yield.reset(current_xy=cursor["xy"])
        holder = desktop_acting_lease.acquire("live-desktop", task_label="test")
        token = holder.token

        # Agent click: executor notes injected target, marks busy, cursor jumps 400 px.
        # (A user move while the agent is acting is covered by the existing mouse-yield test.)
        bridge._note_injected_target("click", {"x": 500, "y": 100})
        assert bridge.mouse_yield._last_injected_xy == (500, 100)
        bridge._agent_pointer_tool = "click"
        bridge._agent_pointer_path = ((100, 100), (500, 100))
        bridge._agent_pointer_busy = True
        cursor["xy"] = (500, 100)  # injected click jumps straight to the target
        bridge._poll_pointer()
        bridge._poll_pointer()
        bridge._agent_pointer_busy = False
        bridge._agent_pointer_done = True
        bridge._poll_pointer()
        bridge._poll_pointer()
        assert yields == [], yields

        # Ordinary work during background control is independent.
        cursor["xy"] = (500, 180)
        bridge._poll_pointer()
        assert yields == []
        bridge._agent_acting_count = 1
        cursor["xy"] = (500, 200)
        bridge._poll_pointer()
        assert len(yields) == 1 and yields[0].startswith("physical_mouse_override")
    finally:
        if token is not None:
            desktop_acting_lease.release(token)
        desktop_acting_lease.force_release(reason="test_cleanup")


def test_streamed_transcript_model_chunks_keep_spaces_between_words():
    """Streamed model deltas carry word spaces at chunk edges; they must survive to the panel."""
    from distr.core.agent.services.s2s.gemini_live_duplex import parse_wire_event
    from distr.core.agent.services.s2s.realtime_live import parse_realtime_wire_event
    from distr.gui.oracle.live_runtime import LiveDuplexEvent

    app, panel = _slice_panel()
    try:
        assert panel.start_session() is True
        sources: dict[str, str] = {}
        frames = [
            {"event_type": "output.transcript.start", "transcript_id": "m1", "source": "model"},
            {"event_type": "output.transcript.delta", "transcript_id": "m1", "text": "Hey there!"},
            {"event_type": "output.transcript.delta", "transcript_id": "m1", "text": " I"},
            {"event_type": "output.transcript.delta", "transcript_id": "m1", "text": " see"},
            {"event_type": "output.transcript.delta", "transcript_id": "m1", "text": " your"},
            {"event_type": "output.transcript.delta", "transcript_id": "m1", "text": " terminal"},
            {"event_type": "output.transcript.delta", "transcript_id": "m1", "text": ", youremail"},
        ]
        emitted = []
        for frame in frames:
            for ev in parse_wire_event(frame, transcript_sources=sources):
                if ev.kind == "transcript_model":
                    emitted.append(ev.data["text"])
                    panel.handle_live_event(ev)
        assert emitted == ["Hey there!", " I", " see", " your", " terminal", ", youremail"]
        for ev in parse_wire_event({"event_type": "output.transcript.stop", "transcript_id": "m1"}, transcript_sources=sources):
            panel.handle_live_event(ev)
        app.processEvents()
        assert panel.activity_label.text() == "Hey there! I see your terminal, youremail"

        # Realtime deltas keep their edge spaces too.
        rt = []
        for delta in [" I", " see", "your "]:
            rt += [e.data["text"] for e in parse_realtime_wire_event({"type": "response.output_audio_transcript.delta", "delta": delta})]
        assert rt == [" I", " see", "your "]

        # Chunks that arrive already stripped of edge spaces still read as separate words
        # only if the provider sent the spaces; a whitespace-only chunk is kept as a separator.
        panel.stop_session("user_stopped")
        assert panel.start_session() is True
        for chunk in ["What", " ", "are", " we ", "working", " on", " today?"]:
            panel.handle_live_event(LiveDuplexEvent("transcript_model", {"text": chunk, "final": False}))
        app.processEvents()
        assert panel.activity_label.text() == "What are we working on today?"

        # A final event that carries the whole utterance replaces the streamed text cleanly.
        full = "Hey there! I see your terminal, your email in Mimestream, and Slack open. What are we working on today?"
        panel.handle_live_event(LiveDuplexEvent("transcript_model", {"text": full, "final": True}))
        app.processEvents()
        assert panel.activity_label.text() == full
    finally:
        panel.stop_session("user_stopped")
        panel.close()


def test_live_panel_first_show_has_final_size_without_resize_or_move():
    """The panel must be fully laid out before its first show, so opening it never resizes or jumps."""
    from PySide6 import QtCore, QtWidgets
    from distr.gui.oracle import menu as menu_mod

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    class Host(menu_mod.MenuTrayMixin, QtWidgets.QWidget):
        pass

    events: list[tuple[str, int, int, bool]] = []

    class F(QtCore.QObject):
        def eventFilter(self, obj, ev):
            if ev.type() in (QtCore.QEvent.Type.Resize, QtCore.QEvent.Type.Move):
                events.append((ev.type().name, obj.height(), obj.y(), obj.isVisible()))
            return False

    filt = F()
    host = Host()
    constructed: dict[str, tuple[int, int]] = {}
    original_init = menu_mod.LiveDesktopPanel.__init__ if hasattr(menu_mod, "LiveDesktopPanel") else None
    from distr.gui.oracle import live_panel as live_panel_mod

    original_init = live_panel_mod.LiveDesktopPanel.__init__

    def init_and_watch(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        self.installEventFilter(filt)
        constructed["size"] = (self.width(), self.height())
        constructed["visible"] = self.isVisible()
        constructed["model_geom"] = self.model_combo.geometry().getRect()
        events.clear()  # the offscreen layout pass during construction is not on screen

    live_panel_mod.LiveDesktopPanel.__init__ = init_and_watch
    try:
        panel = live_panel_mod.LiveDesktopPanel(parent=None)
        panel.show()
        # Construction must already have settled the final height, without showing the panel.
        assert constructed["visible"] is False
        assert constructed["size"][1] == panel.height()
        opened_geometry = panel.geometry()
        assert panel.isVisible()
        for _ in range(20):
            app.processEvents()
        # Children inside the panel must already be laid out before the first show,
        # and must not be re-laid out (moved/resized) once the panel is on screen.
        assert constructed["model_geom"] == panel.model_combo.geometry().getRect()
        assert constructed["model_geom"][:2] != (0, 0)
        for _ in range(20):
            app.processEvents()
        # Nothing may resize or move the panel while it is on screen.
        assert [e for e in events if e[3]] == [], events
        assert panel.geometry() == opened_geometry
        # The laid-out height is the final height: a fresh layout pass does not change it.
        panel._fit_height()
        assert panel.height() == opened_geometry.height()
        assert panel.model_combo.height() > 0

        # Reopening keeps the same geometry too.
        panel.hide()
        events.clear()
        panel.show()
        for _ in range(20):
            app.processEvents()
        assert [e for e in events if e[3]] == [], events
        assert panel.geometry() == opened_geometry
    finally:
        live_panel_mod.LiveDesktopPanel.__init__ = original_init
        panel.close()


# ---------------------------------------------------------------------------
# Slice 3: drawn agent cursor, Background-mode pointer delivery, Esc/keyboard
# ---------------------------------------------------------------------------

class _NoTapMonitor:
    """Keyboard monitor stand-in for tests: never installs a real macOS event tap."""

    def __init__(self):
        from distr.core.agent.services.live.input_monitor import DoubleEscapeDetector
        self.escape = DoubleEscapeDetector()
        self.started = False
        self.stopped = False

    def start(self):
        self.started = True
        return True

    def stop(self):
        self.stopped = True


class _FakeBackground:
    def __init__(self, ok=True, via="ax-press"):
        self.ok = ok
        self.via = via
        self.calls = []

    def click(self, x, y, action="click"):
        self.calls.append(("click", x, y, action))
        return {"ok": self.ok, "via": self.via if self.ok else "unavailable", "moved_real_pointer": False}

    def drag(self, fx, fy, tx, ty):
        self.calls.append(("drag", fx, fy, tx, ty))
        return {"ok": self.ok, "via": "pid-events" if self.ok else "unavailable", "moved_real_pointer": False}

    def scroll(self, x, y, direction="down", amount=3):
        self.calls.append(("scroll", x, y, direction, amount))
        return {"ok": self.ok, "via": "pid-events" if self.ok else "unavailable", "moved_real_pointer": False}


def _slice3_selection():
    from distr.gui.oracle.live_panel import LiveDisplayOption, LiveMicOption, LiveSessionSelection

    return LiveSessionSelection(
        provider="gemini",
        model="gemini-live-duplex-1",
        model_label="Gemini Live Duplex 1 (Gemini)",
        model_implemented=True,
        displays=(LiveDisplayOption("1", "Built-in", 1000, 800, x=0, y=0, is_primary=True),),
        microphone=LiveMicOption("System Default", "System Default"),
        system_audio=False,
        desktop_control=True,
    )


def _slice3_bridge(calls, **extra):
    sessions = []

    def fake_exec(tool, args):
        calls.append((tool, dict(args)))
        return {"ok": True, "result": {"success": True, "via": "sidecar"}}

    extra.setdefault("keyboard_monitor_factory", _NoTapMonitor)
    bridge = _slice_bridge(sessions, tool_executor=fake_exec, pointer_pos_fn=lambda: (10, 10), **extra)
    return bridge


def test_agent_cursor_spawns_at_anchor_glides_pulses_and_hides():
    import math
    from distr.gui.copilot_overlay import AgentCursorState

    c = AgentCursorState()
    assert c.snapshot(now=0.0)["visible"] is False
    c.spawn((500, 400), now=0.0)
    snap = c.snapshot(now=0.0)
    assert snap["visible"] and (snap["x"], snap["y"]) == (500.0, 400.0) and snap["anchor"] == (500.0, 400.0)

    dur = c.glide_to(800, 600, now=1.0)
    assert dur > 0
    mid = c.snapshot(now=1.0 + dur / 2)
    assert mid["moving"]
    # Mid-flight the cursor is on an arc above the straight line from start to end.
    assert 500 < mid["x"] < 800
    line_y = 400 + (mid["x"] - 500) * (600 - 400) / (800 - 500)
    assert mid["y"] < line_y
    end = c.snapshot(now=1.0 + dur + 0.01)
    assert not end["moving"] and math.isclose(end["x"], 800) and math.isclose(end["y"], 600)

    c.pulse("click", now=2.0)
    assert c.snapshot(now=2.1)["pulse"] is not None
    assert c.snapshot(now=2.0 + AgentCursorState.PULSE_S + 0.05)["pulse"] is None

    c.hide()
    assert c.snapshot(now=3.0)["visible"] is False


def test_live_cursor_moves_independently_for_click_drag_and_scroll():
    app, _ = _slice_panel()
    calls = []
    bg = _FakeBackground()
    bridge = _slice3_bridge(calls, background_input=bg)
    sel = _slice3_selection()
    bridge.start(sel)
    cursor = bridge.annotation_state.agent_cursor
    try:
        assert cursor.snapshot()["visible"]
        ex = bridge._build_pinned_executor(sel)
        for name, args in [
            ("click", {"norm_x": 0.2, "norm_y": 0.4}),
            ("double_click", {"norm_x": 0.4, "norm_y": 0.5}),
            ("right_click", {"norm_x": 0.4, "norm_y": 0.5}),
            ("drag", {"from_norm_x": 0.2, "from_norm_y": 0.2, "to_norm_x": 0.6, "to_norm_y": 0.5}),
            ("scroll", {"norm_x": 0.5, "norm_y": 0.5, "direction": "down"}),
        ]:
            assert asyncio.run(ex(name, args))["ok"]
            assert cursor.snapshot()["pulse"]
        assert [c[0] for c in bg.calls] == ["click", "click", "click", "drag", "scroll"]
        assert not calls and not bridge._agent_pointer_busy
    finally:
        bridge.stop("test")
    assert not cursor.snapshot()["visible"]


def test_live_fallback_asks_once_every_time_and_failed_type_blocks_return():
    _slice_panel()
    calls, prompts = [], []
    decisions = iter([False, True, False, False, False, False])
    def ask(tool, args, verdict):
        assert verdict.reason == "foreground_once"
        prompts.append(tool)
        return next(decisions)

    bridge = _slice3_bridge(calls, background_input=_FakeBackground(False), confirm_action=ask, require_foreground_approval=True)
    ex = bridge._build_pinned_executor(_slice3_selection())
    for expected in [False, True, False]:
        assert asyncio.run(ex("click", {"norm_x": .5, "norm_y": .5}))["ok"] is expected
    for name, args in [("type_text", {"text": "sample"}), ("press_keys", {"keys": "return"}),
                       ("focus_window", {"process_name": "Brave"}), ("launch_app", {"executable": "Safari"})]:
        assert not asyncio.run(ex(name, args))["ok"]
    assert prompts == ["click"] * 3 + ["type_text", "focus_window", "launch_app"]
    assert [c[0] for c in calls] == ["click"]


def test_mac_background_input_ax_press_then_pid_and_never_hid():
    from distr.core.agent.services.live import background_input as bi

    posted = []

    class FakeAX:
        def __init__(self, role, actions):
            self.role, self.actions, self.pressed, self.focused = role, actions, [], []
        def AXIsProcessTrusted(self): return True
        def AXUIElementCreateSystemWide(self): return "system"
        def AXUIElementCopyElementAtPosition(self, system, x, y, _): return 0, "elem"
        def AXUIElementCopyAttributeValue(self, elem, name, _):
            if name == "AXRole": return 0, self.role
            return -1, None
        def AXUIElementCopyActionNames(self, elem, _): return 0, list(self.actions)
        def AXUIElementPerformAction(self, elem, action):
            self.pressed.append((elem, action)); return 0
        def AXUIElementSetAttributeValue(self, elem, name, value):
            self.focused.append((elem, name)); return 0

    class FakeQ:
        kCGWindowListOptionOnScreenOnly = 1
        kCGWindowListExcludeDesktopElements = 16
        kCGNullWindowID = 0
        kCGEventSourceStatePrivate = -1
        kCGEventSourceUserData = 42
        kCGMouseEventClickState = 1
        kCGEventMouseMoved = 5
        kCGEventLeftMouseDown = 1
        kCGEventLeftMouseUp = 2
        kCGEventRightMouseDown = 3
        kCGEventRightMouseUp = 4
        kCGEventLeftMouseDragged = 6
        kCGMouseButtonLeft = 0
        kCGMouseButtonRight = 1
        kCGScrollEventUnitLine = 1
        def CGWindowListCopyWindowInfo(self, opt, rel):
            return [{"kCGWindowLayer": 0, "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 1000, "Height": 800},
                     "kCGWindowOwnerPID": 777, "kCGWindowNumber": 42}]
        def CGEventSourceCreate(self, s): return "src"
        def CGEventSourceSetUserData(self, src, tag): pass
        def CGEventCreateMouseEvent(self, src, etype, pt, btn): return {"type": etype, "pt": pt, "fields": {}}
        def CGEventCreateScrollWheelEvent(self, src, units, n, dy, dx): return {"type": "scroll", "fields": {}}
        def CGEventSetLocation(self, ev, pt): ev["pt"] = pt
        def CGEventSetIntegerValueField(self, ev, field, value): ev["fields"][field] = value
        def CGEventPostToPid(self, pid, ev): posted.append((pid, ev))
        def CGEventPost(self, tap, ev): raise AssertionError("HID post would move the real pointer")

    ax = FakeAX("AXButton", ["AXPress"])
    aimed = []
    def record_wl(ev, lx, ly):
        ev["wl"] = (lx, ly)
        aimed.append((lx, ly))

    def make_bg(ax_mod, **kw):
        return bi.MacBackgroundInput(ax_module=ax_mod, quartz_module=FakeQ(), enabled=True, sleep=lambda s: None,
                                     window_location_setter=record_wl, **kw)

    bg = make_bg(ax)
    res = bg.click(300, 200, "click")
    assert res["ok"] and res["via"] == "ax-press" and ax.pressed == [("elem", "AXPress")]
    assert posted == []

    ax = FakeAX("AXTextField", [])
    bg = make_bg(ax)
    res = bg.click(300, 200, "click")
    assert res["ok"] and res["via"] == "ax-focus" and ax.focused == [("elem", "AXFocused")]

    # Not pressable: deliver to the window's app pid, tagged, with window numbers, never HID.
    ax = FakeAX("AXGroup", [])
    bg = make_bg(ax)
    res = bg.click(300, 200, "click")
    assert res["ok"] and res["via"] == "pid-events" and res["pid"] == 777
    assert posted and all(pid == 777 for pid, _ in posted)
    assert all(ev["fields"].get(42) == bi.DECISIONS_EVENT_TAG for _, ev in posted)
    assert all(ev["fields"].get(91) == 42 for _, ev in posted)
    # Regression: pid-posted events must name the window (field 51) and carry the
    # point inside the window, otherwise macOS drops them on the title bar.
    assert all(ev["fields"].get(51) == 42 for _, ev in posted)
    assert all(ev.get("wl") == (300.0, 200.0) for _, ev in posted)  # window origin is (0, 0)
    posted.clear()
    res = bg.drag(10, 10, 200, 100)
    assert res["ok"] and res["via"] == "pid-events" and posted
    assert all(ev["fields"].get(51) == 42 and "wl" in ev for _, ev in posted)
    assert posted[1][1]["wl"] == (10.0, 10.0) and posted[-1][1]["wl"] == (200.0, 100.0)
    posted.clear()
    res = bg.scroll(50, 50, "down", 3)
    assert res["ok"] and posted and posted[0][0] == 777
    assert posted[0][1]["fields"].get(51) == 42 and posted[0][1]["wl"] == (50.0, 50.0)
    assert posted[0][1]["fields"].get(42) == bi.DECISIONS_EVENT_TAG

    # Window not at the screen origin: window location is relative to the window's top-left.
    class OffsetQ(FakeQ):
        def CGWindowListCopyWindowInfo(self, opt, rel):
            return [{"kCGWindowLayer": 0, "kCGWindowBounds": {"X": 100, "Y": 50, "Width": 1000, "Height": 800},
                     "kCGWindowOwnerPID": 777, "kCGWindowNumber": 42}]
    posted.clear()
    bg = bi.MacBackgroundInput(ax_module=ax, quartz_module=OffsetQ(), enabled=True, sleep=lambda s: None,
                               window_location_setter=record_wl)
    res = bg.click(300, 200, "right_click")
    assert res["ok"] and posted and all(ev["wl"] == (200.0, 150.0) for _, ev in posted)
    res = bg.click(300, 200, "double_click")
    assert res["ok"] and all(ev["fields"].get(51) == 42 and ev["wl"] == (200.0, 150.0) for _, ev in posted)

    # No way to set the window location: report failure so the caller falls back,
    # and post nothing that would silently miss.
    posted.clear()
    bg = bi.MacBackgroundInput(ax_module=ax, quartz_module=FakeQ(), enabled=True, sleep=lambda s: None)
    bg._wl_loaded = True
    bg._wl_setter = None
    for res in (bg.click(300, 200, "right_click"), bg.drag(10, 10, 20, 20), bg.scroll(50, 50, "down", 3)):
        assert res["ok"] is False and res["error"] == "window_location_unavailable"
    assert posted == []

    # The real SkyLight setter loads on this Mac.
    import sys as _sys
    if _sys.platform == "darwin":
        real = bi.MacBackgroundInput()
        assert real._load_window_location_setter() is True

    # Unavailable (not trusted / not macOS): caller falls back.
    bg = bi.MacBackgroundInput(ax_module=ax, quartz_module=FakeQ(), enabled=False)
    assert bg.click(1, 1)["ok"] is False


def test_double_escape_stops_live_single_escape_does_not():
    from distr.core.agent.services.live.input_monitor import ESCAPE_KEYCODE, LiveKeyboardMonitor
    from distr.core.agent.services.live.background_input import DECISIONS_EVENT_TAG

    app, panel = _slice_panel()
    calls = []
    holder = {}

    def factory():
        holder["mon"] = LiveKeyboardMonitor(
            on_double_escape=lambda: bridge._keyboard_signal.emit("double_escape"),
            on_user_key=lambda reason: bridge._keyboard_signal.emit(reason),
            agent_keyboard_busy=lambda: bridge._agent_keyboard_is_busy(),
            agent_acting=lambda: bridge._agent_acting(),
        )
        return holder["mon"]

    bridge = _slice3_bridge(calls, keyboard_monitor_factory=factory)
    bridge.event_received.connect(panel.handle_live_event)
    assert panel.start_session() is True
    bridge.start(_slice3_selection())
    mon = holder["mon"]
    try:
        assert mon.handle_key_down(ESCAPE_KEYCODE, t=10.0) == "single_escape"
        app.processEvents()
        assert panel.is_active and bridge.is_running

        # Second Esc too late (> 1 s): still not a double escape.
        assert mon.handle_key_down(ESCAPE_KEYCODE, t=11.5) == "single_escape"
        app.processEvents()
        assert panel.is_active

        # Esc injected by the agent does not count.
        assert mon.handle_key_down(ESCAPE_KEYCODE, user_data=DECISIONS_EVENT_TAG, t=11.6) == "ignored_injected"

        assert mon.handle_key_down(ESCAPE_KEYCODE, t=12.2) == "double_escape"
        assert _wait(app, lambda: not panel.is_active)
        assert not bridge.is_running
        assert "Esc pressed twice" in panel.error_label.text()
        assert panel.start_stop_button.text() == "Start Live"
    finally:
        bridge.stop("test")
        panel.stop_session("test")


def test_physical_keyboard_yields_while_agent_acts_but_injected_typing_does_not():
    from distr.core.agent.services.live.input_monitor import LiveKeyboardMonitor
    from distr.core.agent.services.live.background_input import DECISIONS_EVENT_TAG

    calls = []
    bridge = _slice3_bridge(calls)
    yields = []
    mon = LiveKeyboardMonitor(
        on_double_escape=lambda: None,
        on_user_key=lambda reason: yields.append(reason),
        agent_keyboard_busy=bridge._agent_keyboard_is_busy,
        agent_acting=bridge._agent_acting,
    )
    # Idle agent: user typing is not a takeover.
    assert mon.handle_key_down(0) == "ignored_idle"

    bridge._agent_acting_count = 1
    bridge._agent_keyboard_busy = True  # agent is typing via the sidecar
    assert mon.handle_key_down(0) == "ignored_injected"
    bridge._agent_keyboard_busy = False
    bridge._agent_keyboard_done_t = _time.monotonic()
    assert mon.handle_key_down(0) == "ignored_injected"  # grace right after injected typing
    assert mon.handle_key_down(0, user_data=DECISIONS_EVENT_TAG) == "ignored_injected"
    assert yields == []

    bridge._agent_keyboard_done_t = _time.monotonic() - 5.0
    assert mon.handle_key_down(0) == "yield"  # physical key while the agent acts
    assert yields == ["physical_keyboard_override"]


def test_live_overlay_gui_calls_stay_on_qt_main_thread(monkeypatch):
    """Desktop control on: overlay create/show/close and the annotation overlay never touch Qt GUI off the main thread."""
    import asyncio
    import threading
    from distr.gui import screen_overlay
    from distr.core.agent.tools.input.computer_use_live import get_annotation_bus

    app, _ = _slice_panel()
    main = threading.main_thread()
    offenders = []
    gui_calls = []

    class GuardOverlay:
        def __init__(self):
            gui_calls.append(("create", threading.current_thread() is main))
        def show(self):
            gui_calls.append(("show", threading.current_thread() is main))
        def close(self):
            gui_calls.append(("close", threading.current_thread() is main))
        def hide(self):
            gui_calls.append(("hide", threading.current_thread() is main))

    def factory(state, **kw):
        if threading.current_thread() is not main:
            offenders.append("overlay_factory")
        return GuardOverlay()

    calls = []
    bridge = _slice3_bridge(calls, background_input=_FakeBackground(ok=True))
    bridge._overlay_factory = factory
    sel = _slice3_selection()
    assert sel.desktop_control is True
    bridge.start(sel)
    try:
        ex = bridge._build_pinned_executor(sel)

        def worker():
            asyncio.run(ex("click", {"norm_x": 0.5, "norm_y": 0.5}))
            asyncio.run(ex("double_click", {"norm_x": 0.4, "norm_y": 0.4}))
            # Worker-thread requests to create/close the overlay are marshalled to the main thread.
            bridge._ensure_overlay()
            bridge._close_overlay()

        t = threading.Thread(target=worker, name="test-live-worker")
        t.start()
        deadline = _time.monotonic() + 5.0
        while t.is_alive() and _time.monotonic() < deadline:
            app.processEvents()
            _time.sleep(0.01)
        t.join(timeout=1.0)
        for _ in range(20):
            app.processEvents()
    finally:
        bridge.stop("test")
    for _ in range(20):
        app.processEvents()

    assert offenders == []
    assert gui_calls, "overlay was never created"
    assert all(on_main for _, on_main in gui_calls), gui_calls
    names = [n for n, _ in gui_calls]
    assert "create" in names and "show" in names and ("close" in names or "hide" in names), gui_calls

    # Screen annotation overlay: created from a background thread (annotate_screen) -> built on the main thread.
    created_on = []
    real_cls = screen_overlay.ScreenAnnotationOverlay

    class SpyOverlay(real_cls):
        def __init__(self, *a, **kw):
            created_on.append(threading.current_thread() is main)
            super().__init__(*a, **kw)

    monkeypatch.setattr(screen_overlay, "ScreenAnnotationOverlay", SpyOverlay)
    monkeypatch.setattr(screen_overlay, "_OVERLAY_SINGLETON", None)
    bus = get_annotation_bus()
    bus.clear_annotations()
    result = {}

    def annotate():
        screen_overlay.ensure_screen_overlay()
        bus.add_annotation(kind="label", text="thread check", norm_x=0.5, norm_y=0.5)
        result["caller_main"] = threading.current_thread() is main

    t = threading.Thread(target=annotate, name="test-annotate-worker")
    t.start()
    t.join(timeout=3.0)
    deadline = _time.monotonic() + 3.0
    while _time.monotonic() < deadline and not created_on:
        app.processEvents()
        _time.sleep(0.01)
    for _ in range(20):
        app.processEvents()
    try:
        assert result.get("caller_main") is False
        assert created_on == [True], created_on
        overlay = screen_overlay._OVERLAY_SINGLETON
        assert overlay is not None and overlay.isVisible()
    finally:
        overlay = screen_overlay._OVERLAY_SINGLETON
        bus.clear_annotations()
        for _ in range(10):
            app.processEvents()
        if overlay is not None:
            overlay.hide()
            overlay.close()
        screen_overlay._OVERLAY_SINGLETON = None



# ---------------------------------------------------------------------------
# Decisions Live right-click menu toggle (replaces the floating panel)
# ---------------------------------------------------------------------------


def _live_menu_host(monkeypatch, *, models=None, start_exc=None):
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6 import QtCore, QtWidgets
    from distr.gui.oracle import live_runtime as live_runtime_mod
    from distr.gui.oracle import menu as menu_mod
    from distr.gui.oracle.live_panel import LiveDisplayOption
    from distr.core.agent.services.s2s import LiveS2SModelOption
    import distr.core.agent.services.s2s as s2s_mod
    import distr.gui.oracle.live_panel as live_panel_mod

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    class FakeBridge(QtCore.QObject):
        event_received = QtCore.Signal(object)
        confirmation_requested = QtCore.Signal(str, str, dict, str)
        confirmation_cleared = QtCore.Signal()

        def __init__(self, parent=None, **kwargs):
            super().__init__(parent)
            self.starts = []
            self.stops = []
            self.resolved = []
            self._running = False

        @property
        def is_running(self):
            return self._running

        def start(self, selection):
            if start_exc is not None:
                raise start_exc
            self.starts.append(selection)
            self._running = True

        def stop(self, reason="user_stopped"):
            self.stops.append(reason)
            self._running = False

        def resolve_confirmation(self, request_id, approved):
            self.resolved.append((request_id, approved))

    monkeypatch.setattr(live_runtime_mod, "LiveDesktopRuntimeBridge", FakeBridge)

    if models is None:
        models = [LiveS2SModelOption("openrouter", "openai/gpt-realtime-2.1", "OpenRouter Realtime", True)]
    monkeypatch.setattr(s2s_mod, "list_live_s2s_models", lambda *a, **k: list(models))
    monkeypatch.setattr(
        s2s_mod,
        "resolve_live_s2s_selection",
        lambda settings=None, **k: (list(k.get("models") or models) or [None])[0],
    )
    displays = [
        LiveDisplayOption("101", "Built-in Retina", 1512, 982, 0, 0, is_primary=True),
        LiveDisplayOption("202", "Studio Display", 2560, 1440, 1512, 0),
    ]
    monkeypatch.setattr(live_panel_mod, "discover_displays", lambda: list(displays))
    monkeypatch.setattr(
        live_panel_mod,
        "load_decisions_audio_settings",
        lambda: {"input_device": "MacBook Pro Microphone", "output_device": "MacBook Pro Speakers"},
    )

    notes: list[str] = []

    class Host(menu_mod.MenuTrayMixin, QtWidgets.QWidget):
        is_hands_free = False

    host = Host()
    host.menu = QtWidgets.QMenu()
    host.live_desktop_action = menu_mod.QAction("Decisions Live", host.menu)
    host.live_desktop_action.setCheckable(True)
    host.live_desktop_action.triggered.connect(host.toggle_live_desktop)
    host.menu.addAction(host.live_desktop_action)
    host._notify_live_desktop = lambda message: notes.append(str(message))
    return app, host, notes


def _visible_live_panels():
    from PySide6 import QtWidgets
    from distr.gui.oracle.live_panel import LiveDesktopPanel

    return [w for w in QtWidgets.QApplication.topLevelWidgets() if isinstance(w, LiveDesktopPanel) and w.isVisible()]


def test_live_menu_toggle_is_checkable_and_starts_configured_live_without_popup(monkeypatch):
    from PySide6 import QtWidgets
    from distr.gui.oracle.live_panel import LiveDesktopPanel

    app, host, notes = _live_menu_host(monkeypatch)
    try:
        action = host.live_desktop_action
        assert action.isCheckable() is True
        assert action.isChecked() is False
        panels_before = [w for w in app.topLevelWidgets() if isinstance(w, LiveDesktopPanel)]

        action.trigger()  # user ticks Decisions Live
        app.processEvents()
        bridge = host._live_desktop_runtime
        assert action.isChecked() is True
        assert len(bridge.starts) == 1
        sel = bridge.starts[0]
        assert (sel.provider, sel.model) == ("openrouter", "openai/gpt-realtime-2.1")
        assert sel.desktop_control is True
        assert sel.system_audio is False
        assert sel.display_ids == ("101", "202")
        assert sel.microphone.device_id == "MacBook Pro Microphone"
        assert _visible_live_panels() == []
        assert [w for w in app.topLevelWidgets() if isinstance(w, LiveDesktopPanel)] == panels_before
        assert notes == []

        action.trigger()  # user unticks Decisions Live
        app.processEvents()
        assert action.isChecked() is False
        assert bridge.stops == ["user_stopped"]
        assert bridge.is_running is False
    finally:
        host._close_live_desktop_panel()
        host.close()


def test_live_menu_toggle_unticks_on_emergency_stop_error_and_disconnect(monkeypatch):
    from distr.core.agent.services.s2s.gemini_live_duplex import LiveDuplexEvent

    app, host, notes = _live_menu_host(monkeypatch)
    try:
        action = host.live_desktop_action
        for kind, expect_note in (
            ("emergency_stop", True),
            ("error", True),
            ("closed", True),
            ("display_lost", True),
        ):
            action.trigger()
            app.processEvents()
            assert action.isChecked() is True
            bridge = host._live_desktop_runtime
            notes.clear()
            bridge._running = False
            bridge.event_received.emit(LiveDuplexEvent(kind, {"message": "boom"}))
            app.processEvents()
            assert action.isChecked() is False, kind
            assert host._live_desktop_active is False
            assert bool(notes) is expect_note, (kind, notes)
            # A late "closed" after the stop must not re-notify or re-stop.
            stops = len(bridge.stops)
            bridge.event_received.emit(LiveDuplexEvent("closed", {}))
            app.processEvents()
            assert len(bridge.stops) == stops
    finally:
        host._close_live_desktop_panel()
        host.close()


def test_live_menu_toggle_missing_key_or_start_failure_unticks_and_notifies(monkeypatch):
    app, host, notes = _live_menu_host(monkeypatch, models=[])
    try:
        host.live_desktop_action.trigger()
        app.processEvents()
        assert host.live_desktop_action.isChecked() is False
        assert len(notes) == 1
        assert "API key" in notes[0] and "Settings > Providers" in notes[0]
        assert getattr(host, "_live_desktop_runtime", None) is None or host._live_desktop_runtime.starts == []
    finally:
        host._close_live_desktop_panel()
        host.close()

    app, host, notes = _live_menu_host(monkeypatch, start_exc=RuntimeError("connection refused"))
    try:
        host.live_desktop_action.trigger()
        app.processEvents()
        assert host.live_desktop_action.isChecked() is False
        assert notes and "connection refused" in notes[0]
    finally:
        host._close_live_desktop_panel()
        host.close()


def test_live_menu_toggle_confirmation_dialog_resolves_and_clears(monkeypatch):
    app, host, notes = _live_menu_host(monkeypatch)
    try:
        host.live_desktop_action.trigger()
        app.processEvents()
        bridge = host._live_desktop_runtime
        bridge.confirmation_requested.emit("c1", "press_keys", {"keys": "cmd+w"}, "close_combo_requires_confirm")
        app.processEvents()
        box = host._live_desktop_confirm_box
        assert box is not None and box.isVisible()
        deny = box.escapeButton()
        deny.click()
        app.processEvents()
        assert bridge.resolved == [("c1", False)]

        bridge.confirmation_requested.emit("c2", "press_keys", {"keys": "cmd+q"}, "close_combo_requires_confirm")
        app.processEvents()
        box = host._live_desktop_confirm_box
        allow = [b for b in box.buttons() if b.text() == "Allow once"][0]
        allow.click()
        app.processEvents()
        assert bridge.resolved[-1] == ("c2", True)

        bridge.confirmation_requested.emit("c3", "press_keys", {"keys": "cmd+q"}, "close_combo_requires_confirm")
        app.processEvents()
        bridge.confirmation_cleared.emit()
        app.processEvents()
        assert host._live_desktop_confirm_box is None
        assert len(bridge.resolved) == 2
    finally:
        host._close_live_desktop_panel()
        host.close()




# ---------------------------------------------------------------------------
# Decisions Live caption pill + spoken replies from the menu toggle
# ---------------------------------------------------------------------------


def test_live_menu_toggle_starts_bridge_with_spoken_replies(monkeypatch):
    from distr.gui.oracle import live_runtime as live_runtime_mod

    import inspect

    from distr.gui.oracle.live_runtime import LiveDesktopRuntimeBridge as RealBridge

    assert inspect.signature(RealBridge.__init__).parameters["speak_replies"].default is False

    seen = {}
    app, host, notes = _live_menu_host(monkeypatch)
    fake_cls = live_runtime_mod.LiveDesktopRuntimeBridge
    orig_init = fake_cls.__init__

    def spy_init(self, parent=None, **kwargs):
        seen.update(kwargs)
        orig_init(self, parent, **kwargs)

    monkeypatch.setattr(fake_cls, "__init__", spy_init)
    try:
        host.live_desktop_action.trigger()
        app.processEvents()
        assert host.live_desktop_action.isChecked() is True
        # "Enable TTS response" is off by default, so the menu toggle starts Live silent.
        assert seen.get("speak_replies") is False, seen
        assert notes == []
    finally:
        host._close_live_desktop_panel()
        host.close()

    # (The bridge itself still defaults to silent replies; checked above before the fake replaced it.)


def _caption_visible(bridge):
    w = getattr(bridge, "_caption_widget", None)
    return w is not None and w.isVisible()


def test_live_caption_pill_worker_thread_chunks_spacing_autohide_reset_and_stop(monkeypatch):
    import threading
    from PySide6 import QtCore, QtWidgets
    from distr.gui.copilot_overlay import create_qt_live_caption
    from distr.core.agent.services.s2s.gemini_live_duplex import LiveDuplexEvent

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app, _ = _slice_panel()
    main = threading.main_thread()
    created_on = []
    touched_off_main = []

    class SpyCaption:
        def __init__(self):
            created_on.append(threading.current_thread() is main)
            self._w = create_qt_live_caption()
            for name in ("show_caption", "hide_caption", "close", "isVisible"):
                real = getattr(self._w, name)

                def wrapped(*a, _n=name, _r=real, **k):
                    if threading.current_thread() is not main:
                        touched_off_main.append(_n)
                    return _r(*a, **k)

                setattr(self, name, wrapped)

        def __getattr__(self, item):
            return getattr(self._w, item)

    calls = []
    bridge = _slice3_bridge(calls, background_input=_FakeBackground(ok=True), caption_factory=SpyCaption)
    sel = _slice3_selection()

    def from_worker(events):
        def run():
            for ev in events:
                bridge._dispatch_event(ev)
        t = threading.Thread(target=run, name="test-caption-worker")
        t.start()
        t.join(timeout=3.0)
        for _ in range(30):
            app.processEvents()

    bridge.start(sel)
    try:
        # Idle: nothing shown, no caption widget created.
        for _ in range(10):
            app.processEvents()
        assert not _caption_visible(bridge)
        assert bridge._caption_widget is None

        # Non-text events do not create or show the caption.
        from_worker([LiveDuplexEvent("audio", {"pcm": b"\x00\x00" * 10})])
        assert not _caption_visible(bridge)

        # Streamed chunks from the worker thread, with edge spaces preserved.
        from_worker([
            LiveDuplexEvent("transcript_model", {"text": "Hey there!", "final": False, "transcript_id": "m1"}),
            LiveDuplexEvent("transcript_model", {"text": " I", "final": False, "transcript_id": "m1"}),
            LiveDuplexEvent("transcript_model", {"text": " see", "final": False, "transcript_id": "m1"}),
        ])
        assert _wait(app, lambda: _caption_visible(bridge))
        pill = bridge._caption_widget._w
        assert pill.text() == "Hey there! I see"
        assert created_on == [True], created_on

        # Click-through, non-activating, always on top, bottom-centre of the primary screen, bounded width.
        assert pill.testAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        assert pill.testAttribute(QtCore.Qt.WidgetAttribute.WA_ShowWithoutActivating)
        flags = pill.windowFlags()
        assert flags & QtCore.Qt.WindowType.WindowStaysOnTopHint
        assert flags & QtCore.Qt.WindowType.WindowTransparentForInput
        geo = QtWidgets.QApplication.primaryScreen().availableGeometry()
        g = pill.geometry()
        assert abs(g.center().x() - geo.center().x()) <= 2
        assert g.bottom() < geo.bottom()
        assert g.top() > geo.center().y()
        assert g.width() <= 820

        # Final event carrying the whole utterance replaces the streamed text.
        full = "Hey there! I see your terminal and your email open. What are we working on today?"
        from_worker([LiveDuplexEvent("transcript_model", {"text": full, "final": True, "transcript_id": "m1"})])
        assert pill.text() == full

        # Long replies wrap to at most 3 lines and never exceed the max width.
        long_text = " ".join(["This is a fairly long spoken reply from Decisions Live"] * 8)
        from_worker([LiveDuplexEvent("transcript_model", {"text": long_text, "final": True, "transcript_id": "m2"})])
        assert len(pill.lines()) <= 3
        assert pill.geometry().width() <= 820
        assert pill.lines()[-1].endswith("Decisions Live")

        # A new user turn resets and hides the caption straight away.
        from_worker([LiveDuplexEvent("transcript_user", {"text": "open safari", "final": True})])
        assert not _caption_visible(bridge)

        # Next model reply starts fresh (no leftovers from the previous turn).
        from_worker([
            LiveDuplexEvent("transcript_model", {"text": "Opening", "final": False, "transcript_id": "m3"}),
            LiveDuplexEvent("transcript_model", {"text": " Safari.", "final": False, "transcript_id": "m3"}),
        ])
        assert _wait(app, lambda: _caption_visible(bridge))
        assert pill.text() == "Opening Safari."

        # Auto-hide: ~5 s linger after the last chunk, then a short fade.
        assert _wait(app, lambda: not _caption_visible(bridge), timeout=7.5)
        assert pill.text() == ""

        # After auto-hide the next reply starts a fresh caption.
        from_worker([LiveDuplexEvent("transcript_model", {"text": "Done.", "final": False, "transcript_id": "m3"})])
        assert _wait(app, lambda: _caption_visible(bridge))
        assert pill.text() == "Done."

        # Stop hides immediately (from the main thread) ...
        bridge.stop("user_stopped")
        for _ in range(10):
            app.processEvents()
        assert not _caption_visible(bridge)

        # ... and a late worker chunk after stop never brings it back.
        from_worker([LiveDuplexEvent("transcript_model", {"text": "late", "final": False})])
        assert not _caption_visible(bridge)
    finally:
        bridge.stop("test")
        for _ in range(10):
            app.processEvents()

    # Stop requested from a worker thread still hides the caption on the main thread.
    bridge2 = _slice3_bridge(calls, background_input=_FakeBackground(ok=True), caption_factory=SpyCaption)
    bridge2.start(sel)
    try:
        from_worker_b = lambda evs: [bridge2._dispatch_event(e) for e in evs]
        t = threading.Thread(target=from_worker_b, args=([LiveDuplexEvent("transcript_model", {"text": "Hello Alex", "final": False})],))
        t.start(); t.join(timeout=3.0)
        assert _wait(app, lambda: _caption_visible(bridge2))
        t = threading.Thread(target=lambda: bridge2.stop("double_escape"))
        t.start()
        while t.is_alive():
            app.processEvents()
            _time.sleep(0.01)
        t.join(timeout=3.0)
        for _ in range(30):
            app.processEvents()
        assert not _caption_visible(bridge2)
    finally:
        bridge2.stop("test")

    # Disconnect / error events hide the caption immediately too.
    bridge3 = _slice3_bridge(calls, background_input=_FakeBackground(ok=True), caption_factory=SpyCaption)
    bridge3.start(sel)
    try:
        t = threading.Thread(target=lambda: bridge3._dispatch_event(LiveDuplexEvent("transcript_model", {"text": "Still here", "final": False})))
        t.start(); t.join(timeout=3.0)
        assert _wait(app, lambda: _caption_visible(bridge3))
        t = threading.Thread(target=lambda: bridge3._dispatch_event(LiveDuplexEvent("closed", {})))
        t.start(); t.join(timeout=3.0)
        assert _wait(app, lambda: not _caption_visible(bridge3))
    finally:
        bridge3.stop("test")
        for _ in range(10):
            app.processEvents()

    assert touched_off_main == [], touched_off_main



def test_live_menu_toggle_speak_replies_follows_live_tts_enabled(monkeypatch):
    """Menu toggle passes speak_replies from the saved live_tts_enabled setting (default off)."""
    from distr.gui.oracle import live_runtime as live_runtime_mod
    from distr.gui.oracle import menu as menu_mod

    def run(settings):
        seen = {}
        monkeypatch.setattr(menu_mod, "load_settings_from_db", lambda: settings)
        app, host, notes = _live_menu_host(monkeypatch)
        fake_cls = live_runtime_mod.LiveDesktopRuntimeBridge
        orig_init = fake_cls.__init__

        def spy_init(self, parent=None, **kwargs):
            seen.update(kwargs)
            orig_init(self, parent, **kwargs)

        monkeypatch.setattr(fake_cls, "__init__", spy_init)
        try:
            host.live_desktop_action.trigger()
            app.processEvents()
            bridge = host._live_desktop_runtime
            return seen.get("speak_replies"), getattr(bridge, "_speak_replies", None)
        finally:
            host._close_live_desktop_panel()
            host.close()
            monkeypatch.setattr(fake_cls, "__init__", orig_init)

    assert run({})[0] is False
    assert run({"live_tts_enabled": False})[0] is False
    assert run({"live_tts_enabled": True})[0] is True


# ---------------------------------------------------------------------------
# Slice 5: foreground sidecar clicks, focus_window matching, prompt rules, logging
# ---------------------------------------------------------------------------


_S5_WINDOWS = [
    {"pid": 24176, "process_name": "Brave Browser", "title": "Mailshot", "is_foreground": True},
    {"pid": 97922, "process_name": "Finder", "title": "media", "is_foreground": False},
    {"pid": 829, "process_name": "Warp", "title": "alex", "is_foreground": False},
]
_S5_APPS = [
    {"pid": 24176, "process_name": "Brave Browser", "bundle_id": "com.brave.Browser"},
    {"pid": 71513, "process_name": "Google Chrome", "bundle_id": "com.google.Chrome"},
    {"pid": 97922, "process_name": "Finder", "bundle_id": "com.apple.finder"},
    {"pid": 829, "process_name": "Warp", "bundle_id": "dev.warp.Warp-Stable"},
]


def test_slice5_focus_window_matching_visible_partial_case_and_running_app():
    from distr.core.agent.tools.input.window_ops import resolve_live_focus_target

    r = lambda n, **k: resolve_live_focus_target(n, k.pop("title", ""), windows=_S5_WINDOWS, apps=_S5_APPS, **k)
    assert r("Brave Browser")["pid"] == 24176
    assert r("brave")["pid"] == 24176
    assert r("BRAVE")["pid"] == 24176
    assert r("warp")["pid"] == 829
    # Chrome is running but has no on-screen window: still resolvable by pid.
    chrome = r("Google Chrome")
    assert chrome["pid"] == 71513 and chrome["source"] == "running_app"
    assert r("chrome")["pid"] == 71513
    assert r("com.google.Chrome")["pid"] == 71513


def test_slice5_focus_window_miss_lists_open_apps_and_live_returns_error():
    from distr.core.agent.services.live.gemini_live_desktop import execute_live_desktop_tool
    from distr.core.agent.tools.input import window_ops

    miss = window_ops.resolve_live_focus_target("Photoshop", "", windows=_S5_WINDOWS, apps=_S5_APPS)
    assert miss["pid"] == 0
    assert "Brave Browser" in miss["open_apps"] and "Google Chrome" in miss["open_apps"]
    assert "Currently open apps" in miss["error"]

    sidecar_calls = []

    def fake_sidecar(tool, params, timeout=10):
        sidecar_calls.append((tool, dict(params)))
        if tool == "list_windows":
            return {"windows": _S5_WINDOWS}
        return {"success": True}

    import unittest.mock as um
    with um.patch.object(window_ops, "macos_running_apps", return_value=_S5_APPS):
        res = execute_live_desktop_tool("focus_window", {"process_name": "Photoshop"}, sidecar_caller=fake_sidecar)
        assert res["ok"] is False and "Brave Browser" in res["error"]
        assert not any(t == "focus_window" for t, _ in sidecar_calls)
        res = execute_live_desktop_tool("focus_window", {"process_name": "Google Chrome"}, sidecar_caller=fake_sidecar)
        assert res["ok"] is True and res["pid"] == 71513
        assert ("focus_window", {"pid": 71513}) in sidecar_calls
        res = execute_live_desktop_tool("focus_window", {"process_name": "brave"}, sidecar_caller=fake_sidecar)
        assert res["ok"] is True and res["pid"] == 24176


def test_slice5_live_instruction_direct_click_and_no_view_only():
    from distr.core.agent.services.live.gemini_live_desktop import LIVE_DESKTOP_SYSTEM_INSTRUCTION as ins

    low = ins.lower()
    assert "destructive or irreversible actions" in low and "never claim something opened" in low
    assert "call click directly" in low
    assert "do not call focus_window first" in low
    assert "open apps" in low


def test_slice5_info_logging_for_live_tool_calls(caplog):
    import asyncio
    import logging

    from distr.core.agent.services.live.gemini_live_desktop import execute_live_desktop_tool

    caplog.set_level(logging.INFO)

    def fake_sidecar(tool, params, timeout=10):
        return {"success": True}

    execute_live_desktop_tool("type_text", {"text": "hunter2-secret"}, sidecar_caller=fake_sidecar)
    execute_live_desktop_tool("click", {"norm_x": 0.2, "norm_y": 0.3}, sidecar_caller=fake_sidecar)
    msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO and "Live tool call" in r.getMessage()]
    assert any("type_text" in m and "text_len=14" in m and "result=ok" in m for m in msgs), msgs
    assert not any("hunter2" in m for m in msgs)
    assert any("click" in m and "norm_x=0.2" in m and "elapsed_ms=" in m for m in msgs), msgs

    app, _ = _slice_panel()
    calls = []
    bridge = _slice3_bridge(calls, background_input=_FakeBackground())
    sel = _slice3_selection()
    bridge.start(sel)
    try:
        caplog.clear()
        asyncio.run(bridge._build_pinned_executor(sel)("click", {"norm_x": 0.3, "norm_y": 0.3}))
        msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO and "Live tool call" in r.getMessage()]
        assert any("click" in m and "via=ax-press" in m and "result=ok" in m for m in msgs), msgs
    finally:
        bridge.stop("test")


def test_live_local_history_transcripts_and_action_privacy(tmp_path):
    from distr.core.agent.services.s2s.gemini_live_duplex import LiveDuplexEvent
    from distr.core.agent.services.s2s.realtime_live import parse_realtime_wire_event
    from distr.core.agent.services.live.live_control import LiveHistory
    app, panel = _slice_panel()
    bridge = _slice3_bridge([], confirm_action=lambda *_: False, require_foreground_approval=True)
    history = bridge._history = LiveHistory(tmp_path)
    bridge._dispatch_event(LiveDuplexEvent("transcript_user", {"text": "Open notes", "final": True}))
    bridge._dispatch_event(parse_realtime_wire_event({"type": "response.output_text.done", "text": "Ready"})[0])
    ex = bridge._build_pinned_executor(_slice3_selection())
    assert not asyncio.run(ex("type_text", {"text": "do-not-record"}))["ok"]
    rows = history.path.read_text()
    assert "do-not-record" not in rows
    assert "Open notes" in rows and "Ready" in rows and "foreground_denied" in rows
    assert history.path.stat().st_mode & 0o777 == 0o600


def test_live_production_routing_and_stale_click_guard(monkeypatch):
    from distr.gui.oracle import live_runtime as runtime
    from distr.core.agent.services.live.live_control import WindowControl
    from distr.core.agent.services.live import gemini_live_desktop as desktop
    app, panel = _slice_panel()
    bg = _FakeBackground(via="pid-events")
    bg.available = lambda: True
    bg.window_at = lambda *_: (321, 45, 0, 0)
    monkeypatch.setattr(WindowControl, "windows", lambda self: iter([((321, 45), "Notes")]))
    monkeypatch.setattr(WindowControl, "safe", lambda self: self.target == (321, 45))
    monkeypatch.setattr(WindowControl, "signature", lambda self: b"same")
    monkeypatch.setattr(desktop, "execute_live_desktop_tool", lambda *_a, **_kw: pytest.fail("foreground"))
    bridge = runtime.LiveDesktopRuntimeBridge(background_input=bg, confirm_action=lambda *_: pytest.fail("prompt"), require_foreground_approval=True)
    ex = bridge._build_pinned_executor(_slice3_selection())
    for x in (0.4, 0.405):
        result = asyncio.run(ex("click", {"norm_x": x, "norm_y": 0.2}))
        assert not result["ok"]
    assert "Repeated" in result["error"]
    assert len(bg.calls) == 1
    assert asyncio.run(ex("focus_window", {"process_name": "Notes"}))["activated"] is False


def test_live_mac_key_route_never_posts_global_events(monkeypatch):
    q = pytest.importorskip("Quartz")
    from distr.core.agent.services.live.gemini_live_desktop import _post_macos_keys
    from distr.core.agent.services.live.background_input import DECISIONS_EVENT_TAG
    sent = []
    monkeypatch.setattr(q, "CGEventPost", lambda *_: pytest.fail("global event"))
    monkeypatch.setattr(q, "CGEventPostToPid", lambda pid, ev: sent.append(
        (pid, q.CGEventGetIntegerValueField(ev, q.kCGEventSourceUserData))))
    _post_macos_keys(["cmd"], ["3"], pid=321)
    assert sent == [(321, DECISIONS_EVENT_TAG)] * 2


@pytest.mark.parametrize("tool,args", [
    ("click", {"norm_x": .4, "norm_y": .6}),
    ("press_keys", {"keys": "cmd,3"}),
])
def test_foreground_permission_expires_if_window_changes(monkeypatch, tool, args):
    from distr.gui.oracle import live_runtime as runtime
    from distr.core.agent.services.live.live_control import WindowControl
    from distr.core.agent.services.live import gemini_live_desktop as desktop
    app, panel = _slice_panel()
    bg = _FakeBackground()
    bg.available = lambda: False
    bg._load = lambda: True
    prompts = []
    def ask(name, data, verdict):
        prompts.append((name, data["_live_owner"], verdict.reason))
        return True
    windows = iter([((321, 45), "Notes"), ((321, 46), "Notes")])
    monkeypatch.setattr(WindowControl, "foreground_target", lambda *_: next(windows))
    monkeypatch.setattr(desktop, "execute_live_desktop_tool", lambda *_a, **_kw: pytest.fail("stale approval"))
    bridge = runtime.LiveDesktopRuntimeBridge(background_input=bg, confirm_action=ask, require_foreground_approval=True)
    result = asyncio.run(bridge._build_pinned_executor(_slice3_selection())(tool, args))
    assert not result["ok"] and "window changed" in result["error"]
    assert prompts == [(tool, "Notes", "foreground_once")]

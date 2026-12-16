"""Live screen over WebRTC (remote app "Chrome Remote (WebRTC)" transport)."""

import asyncio
import importlib.util
import json
import sys
import threading
import time
import types
from pathlib import Path
from unittest.mock import Mock

import pytest

_TG_DIR = Path(__file__).resolve().parents[2] / "distr" / "core" / "integrations" / "telegram"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


webrtc_screen = _load("webrtc_screen_test", _TG_DIR / "webrtc_screen.py")

_fake_tg_pkg = types.ModuleType("distr.core.integrations.telegram")
_fake_tg_pkg.__path__ = [str(_TG_DIR)]
_fake_tg_utils = types.ModuleType("distr.core.integrations.telegram.utils")
_fake_tg_utils.hash_channel_id = lambda value: f"hash_{value}"
_fake_tg_utils.relay_internal_token = lambda: "test-token"
_TG_KEYS = ("distr.core.integrations.telegram", "distr.core.integrations.telegram.utils")
_prior_tg = {k: sys.modules[k] for k in _TG_KEYS if k in sys.modules}
try:
    sys.modules["distr.core.integrations.telegram"] = _fake_tg_pkg
    sys.modules["distr.core.integrations.telegram.utils"] = _fake_tg_utils
    remote_control = _load("remote_control_webrtc_test", _TG_DIR / "remote_control.py")
finally:
    for _k in _TG_KEYS:
        if _k in _prior_tg:
            sys.modules[_k] = _prior_tg[_k]
        else:
            sys.modules.pop(_k, None)


class _SyntheticGrabber:
    """Stands in for the real display grab; never touches the screen."""

    def __init__(self, geometry):
        self.size = webrtc_screen.target_size(geometry["width"], geometry["height"])

    def grab(self):
        import av

        frame = av.VideoFrame(self.size[0], self.size[1], "yuv420p")
        for plane, fill in zip(frame.planes, (90, 128, 128)):
            plane.update(bytes([fill]) * plane.buffer_size)
        return frame


@pytest.mark.parametrize(
    "size,expected",
    [((1920, 1080), (1920, 1080)), ((3024, 1964), (2462, 1600)), ((1280, 720), (1280, 720)), ((1511, 981), (1510, 980))],
)
def test_target_size_fits_limits_and_is_even(size, expected):
    assert webrtc_screen.target_size(*size) == expected


def test_target_size_sends_retina_pixels_within_limits():
    # A 1512x982-point Retina panel is 3024x1964 pixels: sent at 2462x1600, not 1512x982.
    assert webrtc_screen.target_size(1512, 982, pixel_scale=2.0) == (2462, 1600)
    assert webrtc_screen.target_size(1920, 1080, pixel_scale=1.0) == (1920, 1080)
    assert webrtc_screen.target_size(1920, 1080, pixel_scale=0) == (1920, 1080)


def test_tune_encoders_widens_aiortc_bitrate_bounds(monkeypatch):
    from aiortc.codecs import h264, vpx

    for module in (h264, vpx):
        for name in ("MIN_BITRATE", "DEFAULT_BITRATE", "MAX_BITRATE"):
            monkeypatch.setattr(module, name, getattr(module, name))
    webrtc_screen.tune_encoders()
    assert (h264.MIN_BITRATE, h264.DEFAULT_BITRATE, h264.MAX_BITRATE) == (2_000_000, 6_000_000, 12_000_000)
    assert (vpx.MIN_BITRATE, vpx.DEFAULT_BITRATE, vpx.MAX_BITRATE) == (1_500_000, 5_000_000, 10_000_000)
    encoder = h264.H264Encoder()
    encoder.target_bitrate = 100_000_000  # a high receiver estimate is capped at the new max
    assert encoder.target_bitrate == 12_000_000


def test_tune_ice_gathering_skips_non_default_stun_and_caps_timeout(monkeypatch):
    from types import SimpleNamespace
    from aioice import ice

    probed = []
    seen_timeouts = []

    async def fake_srflx(protocol, stun_server):
        probed.append((protocol.local_candidate.host, stun_server))
        return ("cand", None)

    async def fake_gather(self, component, addresses, timeout=5):
        seen_timeouts.append(timeout)
        return []

    monkeypatch.setattr(ice, "server_reflexive_candidate", fake_srflx)
    monkeypatch.setattr(ice.Connection, "get_component_candidates", fake_gather)
    monkeypatch.setattr(webrtc_screen, "_default_outbound_ipv4", lambda: "192.168.1.3")

    webrtc_screen.tune_ice_gathering()
    # Idempotent: calling twice does not double-wrap.
    webrtc_screen.tune_ice_gathering()

    primary = SimpleNamespace(local_candidate=SimpleNamespace(host="192.168.1.3"), receiver=None)
    vpn = SimpleNamespace(local_candidate=SimpleNamespace(host="10.10.10.7"), receiver=None)
    receiver = SimpleNamespace(_protocols=[primary, vpn])
    primary.receiver = receiver
    vpn.receiver = receiver

    async def run():
        assert await ice.server_reflexive_candidate(primary, ("stun.l.google.com", 19302)) == ("cand", None)
        with pytest.raises(TimeoutError):
            await ice.server_reflexive_candidate(vpn, ("stun.l.google.com", 19302))
        await ice.Connection.get_component_candidates(SimpleNamespace(), 1, [], timeout=5)

    asyncio.run(run())
    assert probed == [("192.168.1.3", ("stun.l.google.com", 19302))]
    assert seen_timeouts == [webrtc_screen.ICE_GATHER_TIMEOUT_SECONDS]


def test_quality_presets_and_fps_controls():
    assert webrtc_screen.clamp_fps(1) == webrtc_screen.MIN_FPS
    assert webrtc_screen.clamp_fps(60) == webrtc_screen.MAX_FPS
    assert webrtc_screen.clamp_fps("24") == 24
    assert webrtc_screen.clamp_fps("invalid") == webrtc_screen.FPS
    assert webrtc_screen.parse_fps('{"command": "set_fps", "fps": 24}') == 24
    assert webrtc_screen.parse_fps('{"command": "set_fps", "fps": 2}') == webrtc_screen.MIN_FPS
    assert webrtc_screen.parse_fps('{"command": "mouse_move", "x": 1, "y": 2}') is None
    low = webrtc_screen.quality_preset("low")
    assert (low["max_width"], low["max_height"]) == (1280, 720)
    assert webrtc_screen.quality_preset("unknown") == webrtc_screen.QUALITY_PRESETS["high"]

    grabber = webrtc_screen.ScreenGrabber({"x": 0, "y": 0, "width": 2560, "height": 1440})
    grabber.set_max_size(1280, 720)
    assert grabber.size == (1280, 720)
    grabber.set_max_size(1920, 1080)
    assert grabber.size == (1920, 1080)


def test_loopback_streams_system_audio_track_when_requested(monkeypatch):
    from aiortc import RTCPeerConnection, RTCSessionDescription

    monkeypatch.setattr(webrtc_screen, "screen_capture_allowed", lambda: True)
    stopped = []

    class _FakeAudioSource:
        def read_frame_bytes(self):
            return b"\x01\x00" * (webrtc_screen.AUDIO_FRAME_SAMPLES * webrtc_screen.AUDIO_CHANNELS)

        def stop(self):
            stopped.append(True)

    server = webrtc_screen.WebRTCScreenServer(
        Mock(),
        grabber_factory=_SyntheticGrabber,
        stun_urls=[],
        audio_factory=_FakeAudioSource,
    )
    geometry = {"x": 0, "y": 0, "width": 1280, "height": 720}

    async def run():
        pc = RTCPeerConnection()
        pc.addTransceiver("video", direction="recvonly")
        pc.addTransceiver("audio", direction="recvonly")
        pc.createDataChannel("input")
        audio_frames = []

        @pc.on("track")
        def on_track(track):
            if track.kind == "audio":
                async def pull():
                    try:
                        while len(audio_frames) < 5:
                            audio_frames.append(await track.recv())
                    except Exception:
                        pass
                asyncio.ensure_future(pull())

        await pc.setLocalDescription(await pc.createOffer())
        loop = asyncio.get_running_loop()
        answer = await loop.run_in_executor(
            None,
            lambda: server.answer(
                pc.localDescription.sdp, "offer", geometry, "audio-sess-1", stream_audio=True,
            ),
        )
        assert answer["audio"] is True
        assert "m=audio" in answer["sdp"]
        await pc.setRemoteDescription(RTCSessionDescription(answer["sdp"], "answer"))
        deadline = time.monotonic() + 10
        while len(audio_frames) < 3 and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        await pc.close()
        await loop.run_in_executor(None, server.close, "audio-sess-1")
        return audio_frames

    frames = asyncio.run(run())
    assert len(frames) >= 3
    assert stopped == [True]


def test_target_size_rejects_empty_screen():
    with pytest.raises(ValueError):
        webrtc_screen.target_size(0, 900)


def test_parse_input_accepts_pointer_commands_only():
    move = webrtc_screen.parse_input(json.dumps({"command": "mouse_move", "x": 5.6, "y": "7", "screen_number": 2}))
    assert move == {"command": "mouse_move", "button": "left", "x": 5, "y": 7, "screen_number": 2}
    up = webrtc_screen.parse_input('{"command": "mouse_up", "button": "right"}')
    assert up == {"command": "mouse_up", "button": "right", "screen_number": 1}
    assert webrtc_screen.parse_input('{"command": "type_text", "text": "x"}') is None
    assert webrtc_screen.parse_input('{"command": "mouse_down"}') is None
    assert webrtc_screen.parse_input("not json") is None
    assert webrtc_screen.parse_input('{"command": "mouse_down", "x": 1, "y": 2, "button": "evil"}')["button"] == "left"


def test_parse_input_accepts_bounded_scroll():
    assert webrtc_screen.parse_input('{"command": "scroll", "dx": 3.7, "dy": -12}') == {"command": "scroll", "dx": 3, "dy": -12}
    assert webrtc_screen.parse_input('{"command": "scroll", "dx": 0, "dy": 99999}') == {"command": "scroll", "dx": 0, "dy": 2000}
    assert webrtc_screen.parse_input('{"command": "scroll", "dx": 0, "dy": 0}') is None
    assert webrtc_screen.parse_input('{"command": "scroll", "dy": "up"}') is None


def test_input_pump_coalesces_moves_and_releases_held_button():
    seen = []
    gate = threading.Event()

    def handler(msg):
        gate.wait(2)
        seen.append((msg["command"], msg.get("x")))

    pump = webrtc_screen.InputPump(handler)
    pump.put({"command": "mouse_down", "x": 1, "y": 1, "button": "left"})
    for x in range(2, 30):
        pump.put({"command": "mouse_move", "x": x, "y": 1})
    pump.stop()
    gate.set()
    pump._thread.join(2)
    assert seen[0] == ("mouse_down", 1)
    assert seen[-2] == ("mouse_move", 29)
    assert len(seen) < 10  # stale moves were dropped
    assert seen[-1] == ("mouse_up", None)  # session ended mid-drag


def test_answer_refuses_without_screen_recording_permission(monkeypatch):
    monkeypatch.setattr(webrtc_screen, "screen_capture_allowed", lambda: False)
    server = webrtc_screen.WebRTCScreenServer(Mock(), grabber_factory=_SyntheticGrabber, stun_urls=[])
    with pytest.raises(RuntimeError, match="Screen Recording"):
        server.answer("v=0\r\nm=video 9 UDP\r\n", "offer", {"width": 100, "height": 100}, "s")


def test_answer_rejects_non_video_offer():
    server = webrtc_screen.WebRTCScreenServer(Mock(), grabber_factory=_SyntheticGrabber, stun_urls=[])
    with pytest.raises(RuntimeError, match="Invalid WebRTC offer"):
        server.answer("v=0\r\n", "offer", {"width": 100, "height": 100}, "s")


def test_loopback_streams_video_and_delivers_input(monkeypatch):
    from aiortc import RTCPeerConnection, RTCSessionDescription

    monkeypatch.setattr(webrtc_screen, "screen_capture_allowed", lambda: True)
    inputs = []
    pointer = {"x": 30, "y": 50}

    class Grabber(_SyntheticGrabber):
        def pointer_position(self):
            return dict(pointer) if pointer else None

    server = webrtc_screen.WebRTCScreenServer(inputs.append, grabber_factory=Grabber, stun_urls=[])
    geometry = {"x": 0, "y": 0, "width": 1920, "height": 1080}

    async def run():
        pc = RTCPeerConnection()
        pc.addTransceiver("video", direction="recvonly")
        channel = pc.createDataChannel("input")
        frames = []
        messages = asyncio.Queue()
        got_track = asyncio.Event()

        @channel.on("message")
        def on_message(raw):
            messages.put_nowait(json.loads(raw))

        @pc.on("track")
        def on_track(track):
            async def pull():
                try:
                    while True:
                        frames.append(await track.recv())
                except Exception:
                    pass

            asyncio.ensure_future(pull())
            got_track.set()

        await pc.setLocalDescription(await pc.createOffer())
        loop = asyncio.get_running_loop()
        answer = await loop.run_in_executor(None, server.answer, pc.localDescription.sdp, "offer", geometry, "sess-1")
        assert (answer["width"], answer["height"]) == (1920, 1080)
        assert answer["pointer"] == {"x": 30, "y": 50}
        await pc.setRemoteDescription(RTCSessionDescription(answer["sdp"], "answer"))
        deadline = time.monotonic() + 15
        while (len(frames) < 10 or channel.readyState != "open") and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        pointer.update(x=960, y=540)
        assert messages.empty()  # no continuous cursor broadcasts
        channel.send(json.dumps({"command": "sync_pointer", "sync_id": "voice_1_100"}))
        assert await asyncio.wait_for(messages.get(), timeout=2) == {
            "type": "pointer_synced", "sync_id": "voice_1_100", "pointer": {"x": 960, "y": 540},
        }
        pointer.clear()
        channel.send(json.dumps({"command": "sync_pointer", "sync_id": "voice_2_100"}))
        assert await asyncio.wait_for(messages.get(), timeout=2) == {
            "type": "pointer_synced", "sync_id": "voice_2_100", "pointer": None,
        }
        channel.send(json.dumps({"command": "follow_desktop_pointer"}))
        assert await asyncio.wait_for(messages.get(), timeout=2) == {
            "type": "desktop_pointer", "pointer_sequence": 0, "pointer": None,
        }
        pointer.update(x=960, y=540)
        assert await asyncio.wait_for(messages.get(), timeout=2) == {
            "type": "desktop_pointer", "pointer_sequence": 0, "pointer": {"x": 960, "y": 540},
        }
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(messages.get(), timeout=0.2)

        channel.send(json.dumps({
            "command": "mouse_move", "x": 10, "y": 20, "screen_number": 1, "pointer_sequence": 1,
        }))
        assert await asyncio.wait_for(messages.get(), timeout=2) == {
            "type": "desktop_pointer", "pointer_sequence": 1, "pointer": {"x": 960, "y": 540},
        }
        channel.send(json.dumps({"command": "type_text", "text": "ignored"}))
        await asyncio.sleep(0.5)
        # A close for another session id must not end this one.
        assert await loop.run_in_executor(None, server.close, "other") is False
        assert server.active_track is not None
        await pc.close()
        await asyncio.sleep(0.5)
        return frames

    frames = asyncio.run(run())
    assert len(frames) >= 10
    assert (frames[-1].width, frames[-1].height) == (1920, 1080)
    assert inputs == [{
        "command": "mouse_move", "button": "left", "x": 10, "y": 20, "screen_number": 1, "pointer_sequence": 1,
    }]
    deadline = time.monotonic() + 5
    while server.active_track is not None and time.monotonic() < deadline:
        time.sleep(0.1)
    assert server.active_track is None  # browser hang-up ends the session


class _SignalCollector:
    def emit(self, *_args):
        return None


class _Host(remote_control.TelegramRemoteControlMixin):
    def __init__(self):
        self.remote_control_command_received = _SignalCollector()
        self._remote_control_lock = threading.Lock()
        self.responses = []

    def _send_websocket_message(self, message):
        self.responses.append(message)


def _host_with_server(server):
    host = _Host()
    host._webrtc_server = server
    host._get_screens_list = Mock(return_value=[{"screen_number": 2, "geometry": {"x": 1920, "y": 0, "width": 1512, "height": 982}}])
    return host


def test_offer_is_answered_on_fast_path_without_input_lock():
    server = Mock()
    server.answer.return_value = {"sdp": "answer-sdp", "type": "answer", "width": 1512, "height": 982}
    host = _host_with_server(server)
    with host._remote_control_lock:  # a long mouse/keyboard command must not block signalling
        host._handle_remote_control_command({
            "command": "webrtc_offer", "request_id": "r1",
            "data": {"sdp": "offer-sdp", "type": "offer", "screen_number": 2, "session_id": "abc"},
        })
    server.answer.assert_called_once_with("offer-sdp", "offer", {"x": 1920, "y": 0, "width": 1512, "height": 982}, "abc", ice_servers=None)
    assert host.responses == [{
        "type": "remote_control_response", "command": "webrtc_offer", "request_id": "r1",
        "data": {"sdp": "answer-sdp", "type": "answer", "width": 1512, "height": 982, "screen_number": 2, "all_screens": False},
    }]


def test_offer_errors_are_plain_responses():
    server = Mock()
    server.answer.side_effect = RuntimeError(webrtc_screen.PERMISSION_ERROR)
    host = _host_with_server(server)
    host._handle_remote_control_command({"command": "webrtc_offer", "request_id": "r2", "data": {"screen_number": 2}})
    assert host.responses[-1]["error"] == webrtc_screen.PERMISSION_ERROR
    host._handle_remote_control_command({"command": "webrtc_offer", "request_id": "r3", "data": {"screen_number": 9}})
    assert host.responses[-1]["error"] == "Screen 9 not found"


def test_close_targets_the_session():
    server = Mock()
    server.close.return_value = True
    host = _host_with_server(server)
    host._handle_remote_control_command({"command": "webrtc_close", "request_id": "r4", "data": {"session_id": "abc"}})
    server.close.assert_called_once_with("abc")
    assert host.responses[-1]["data"] == {"success": True, "closed": True}


def test_data_channel_input_moves_presses_and_releases(monkeypatch):
    fake = Mock()
    monkeypatch.setattr(remote_control, "pyautogui", fake)
    monkeypatch.setattr(remote_control.platform, "system", lambda: "Linux")
    host = _Host()
    host._move_mouse_to = Mock()
    host._apply_webrtc_input({"command": "mouse_down", "x": 3, "y": 4, "screen_number": 2, "button": "left"})
    host._move_mouse_to.assert_called_once_with(3, 4, 2, instant=True)
    fake.mouseDown.assert_called_once_with(button="left")
    host._apply_webrtc_input({"command": "mouse_up", "button": "left", "screen_number": 2})
    fake.mouseUp.assert_called_once_with(button="left")
    assert host._move_mouse_to.call_count == 1


def test_sanitize_ice_servers_keeps_known_hosts_and_falls_back():
    cleaned = webrtc_screen.sanitize_ice_servers([
        {"urls": "turn:evil.example:3478", "username": "x", "credential": "yyyyyyyy"},
        {"urls": "turn:decisions.tensology.com:3478?transport=udp", "username": "1700:rc", "credential": "abcd1234"},
        {"urls": "stun:stun.l.google.com:19302"},
    ])
    assert cleaned[0]["urls"] == "turn:decisions.tensology.com:3478?transport=udp"
    assert cleaned[0]["username"] == "1700:rc"
    assert cleaned[1] == {"urls": "stun:stun.l.google.com:19302"}
    assert webrtc_screen.sanitize_ice_servers([{"urls": "turn:evil.example:3478"}]) == [
        {"urls": "stun:stun.l.google.com:19302"}
    ]


def test_offer_forwards_relay_ice_servers():
    server = Mock()
    server.answer.return_value = {"sdp": "answer-sdp", "type": "answer", "width": 1512, "height": 982}
    host = _host_with_server(server)
    ice = [{"urls": "turn:decisions.tensology.com:3478?transport=udp", "username": "1700:rc", "credential": "abcd1234"}]
    host._handle_remote_control_command({
        "command": "webrtc_offer", "request_id": "r1",
        "data": {"sdp": "offer-sdp", "type": "offer", "screen_number": 2, "session_id": "abc", "ice_servers": ice},
    })
    server.answer.assert_called_once_with(
        "offer-sdp", "offer", {"x": 1920, "y": 0, "width": 1512, "height": 982}, "abc", ice_servers=ice,
    )


class _FakeQuartz(types.ModuleType):
    """Records Quartz mouse events instead of posting them (never moves the real mouse)."""

    def __init__(self):
        super().__init__("Quartz")
        self.posted = []
        names = ("kCGMouseButtonLeft", "kCGMouseButtonRight", "kCGMouseButtonCenter", "kCGEventLeftMouseDown",
                 "kCGEventLeftMouseUp", "kCGEventLeftMouseDragged", "kCGEventRightMouseDown", "kCGEventRightMouseUp",
                 "kCGEventRightMouseDragged", "kCGEventOtherMouseDown", "kCGEventOtherMouseUp",
                 "kCGEventOtherMouseDragged", "kCGEventMouseMoved", "kCGHIDEventTap", "kCGMouseEventClickState", "kCGScrollEventUnitPixel")
        for name in names:
            setattr(self, name, name)
        self.kCGEventFlagMaskCommand = 1 << 20
        self.kCGEventFlagMaskControl = 1 << 18
        self.kCGEventFlagMaskAlternate = 1 << 19
        self.kCGEventFlagMaskShift = 1 << 17
        self.location = types.SimpleNamespace(x=100.0, y=200.0)

    def CGEventCreate(self, _source):
        return None

    def CGEventGetLocation(self, _event):
        return self.location

    def CGEventCreateMouseEvent(self, _source, kind, point, button):
        return {"kind": kind, "point": tuple(point), "button": button}

    def CGEventSetIntegerValueField(self, event, field, value):
        event[field] = value

    def CGEventCreateScrollWheelEvent(self, _source, unit, count, dy, dx):
        return {"kind": "scroll", "unit": unit, "dy": dy, "dx": dx}

    def CGEventCreateKeyboardEvent(self, _source, keycode, is_down):
        return {"kind": "key", "keycode": keycode, "is_down": bool(is_down), "flags": 0}

    def CGEventSetFlags(self, event, flags):
        event["flags"] = flags

    def CGEventPost(self, _tap, event):
        self.posted.append(event)


def test_mac_input_posts_drags_click_counts_and_scrolls(monkeypatch):
    quartz = _FakeQuartz()
    monkeypatch.setitem(sys.modules, "Quartz", quartz)
    monkeypatch.setattr(remote_control, "pyautogui", Mock())
    monkeypatch.setattr(remote_control.platform, "system", lambda: "Darwin")
    host = _Host()
    host._move_mouse_to = Mock()
    host._get_screens_list = lambda: [{"screen_number": 1, "geometry": {"x": 0, "y": 0, "width": 1920, "height": 1080}}]
    host._apply_webrtc_input({"command": "mouse_down", "x": 100, "y": 200, "screen_number": 1, "button": "left"})
    host._move_mouse_to.assert_called_once_with(100, 200, 1, instant=True)
    # Held moves are "dragged" events (clamped to the screen), not plain moves.
    host._apply_webrtc_input({"command": "mouse_move", "x": 5000, "y": 300, "screen_number": 1, "button": "left"})
    assert host._move_mouse_to.call_count == 1
    host._apply_webrtc_input({"command": "mouse_up", "x": 1919, "y": 300, "screen_number": 1, "button": "left"})
    kinds = [e["kind"] for e in quartz.posted]
    assert kinds == ["kCGEventLeftMouseDown", "kCGEventLeftMouseDragged", "kCGEventLeftMouseDragged", "kCGEventLeftMouseUp"]
    assert quartz.posted[1]["point"] == (1919, 300)
    # A quick second tap at the same spot is a double-click.
    quartz.posted.clear()
    time.sleep(0.6)  # long after the drag: the next press starts a new click
    for _ in range(2):
        host._apply_webrtc_input({"command": "mouse_down", "x": 100, "y": 200, "screen_number": 1, "button": "left"})
        host._apply_webrtc_input({"command": "mouse_up", "x": 100, "y": 200, "screen_number": 1, "button": "left"})
    presses = [e for e in quartz.posted if e["kind"] in ("kCGEventLeftMouseDown", "kCGEventLeftMouseUp")]
    assert [e["kCGMouseEventClickState"] for e in presses] == [1, 1, 2, 2]
    quartz.posted.clear()
    host._apply_webrtc_input({"command": "scroll", "dx": 0, "dy": -40})
    assert quartz.posted == [{"kind": "scroll", "unit": "kCGScrollEventUnitPixel", "dy": -40, "dx": 0}]


def test_answer_reports_pointer_for_touch_cursor(monkeypatch):
    from aiortc import RTCPeerConnection

    monkeypatch.setattr(webrtc_screen, "screen_capture_allowed", lambda: True)

    class PointerGrabber(_SyntheticGrabber):
        def pointer_position(self):
            return {"x": 640, "y": 360}

    server = webrtc_screen.WebRTCScreenServer(lambda m: None, grabber_factory=PointerGrabber, stun_urls=[])

    async def run():
        pc = RTCPeerConnection()
        pc.addTransceiver("video", direction="recvonly")
        pc.createDataChannel("input")
        await pc.setLocalDescription(await pc.createOffer())
        loop = asyncio.get_running_loop()
        answer = await loop.run_in_executor(None, server.answer, pc.localDescription.sdp, "offer",
                                            {"x": 0, "y": 0, "width": 1280, "height": 720}, "sess-p")
        await pc.close()
        await loop.run_in_executor(None, server.close, None)
        return answer

    assert asyncio.run(run())["pointer"] == {"x": 640, "y": 360}


def test_union_geometry_uses_real_arrangement():
    screens = [
        {"x": 0, "y": 0, "width": 1512, "height": 982},
        {"screen_number": 2, "geometry": {"x": -1920, "y": -50, "width": 1920, "height": 1080}},
        {"x": 1512, "y": -80, "width": 1920, "height": 1080},
    ]
    assert webrtc_screen.union_geometry(screens) == {"x": -1920, "y": -80, "width": 5352, "height": 1110}


def test_composite_display_frames_places_screens_on_union_canvas():
    import numpy as np

    left = {"x": 0, "y": 0, "width": 10, "height": 8}
    right = {"x": 12, "y": 2, "width": 6, "height": 4}
    union = webrtc_screen.union_geometry([left, right])
    assert union == {"x": 0, "y": 0, "width": 18, "height": 8}
    left_frame = np.zeros((8, 10, 3), np.uint8)
    left_frame[:] = (255, 0, 0)
    right_frame = np.zeros((4, 6, 3), np.uint8)
    right_frame[:] = (0, 0, 255)
    canvas, fmt = webrtc_screen.composite_display_frames(
        union,
        [(left, left_frame, "rgb24"), (right, right_frame, "rgb24")],
        scale=2.0,
    )
    assert fmt == "bgra"
    assert canvas.shape == (16, 36, 4)
    assert list(canvas[0, 0]) == [0, 0, 255, 255]
    assert list(canvas[4, 24]) == [255, 0, 0, 255]
    assert list(canvas[0, 20, :3]) == [0, 0, 0]


def test_grabber_combined_uses_union_size(monkeypatch):
    displays = [
        {"x": 0, "y": 0, "width": 100, "height": 80},
        {"x": 120, "y": 0, "width": 40, "height": 80},
    ]
    monkeypatch.setattr(webrtc_screen.ScreenGrabber, "_pixel_scale", lambda self: 1.0)
    grabber = webrtc_screen.ScreenGrabber({"x": 0, "y": 0, "width": 1, "height": 1}, displays=displays)
    assert grabber.geometry == {"x": 0, "y": 0, "width": 160, "height": 80}
    assert grabber.size == webrtc_screen.target_size(160, 80, pixel_scale=1.0)




def test_parse_viewport_accepts_desktop_rect_only():
    assert webrtc_screen.parse_viewport('{"command": "viewport", "x": -10, "y": 2, "width": 100.4, "height": 80}') == {
        "x": -10, "y": 2, "width": 100, "height": 80,
    }
    assert webrtc_screen.parse_viewport('{"command": "mouse_move", "x": 1, "y": 2}') is None
    assert webrtc_screen.parse_viewport('{"command": "viewport", "x": 0, "y": 0, "width": 0, "height": 10}') is None
    assert webrtc_screen.parse_viewport("not json") is None


def test_intersect_rect_clips_to_union():
    union = {"x": -1920, "y": -80, "width": 5352, "height": 1110}
    view = webrtc_screen.intersect_rect(union, {"x": 0, "y": 0, "width": 1512, "height": 982})
    assert view == {"x": 0, "y": 0, "width": 1512, "height": 982}
    assert webrtc_screen.intersect_rect(union, {"x": 9000, "y": 0, "width": 10, "height": 10}) is None


def test_grabber_viewport_matches_single_screen_size(monkeypatch):
    """A crop the size of screen 1 is encoded at the same size as that display alone."""
    displays = [
        {"x": 0, "y": 0, "width": 1512, "height": 982},
        {"x": -1920, "y": -50, "width": 1920, "height": 1080},
        {"x": 1512, "y": -80, "width": 1920, "height": 1080},
    ]
    monkeypatch.setattr(webrtc_screen.ScreenGrabber, "_pixel_scale", lambda self: 2.0)
    monkeypatch.setattr(webrtc_screen.ScreenGrabber, "_pixel_scale_for", lambda self, geo: 2.0)
    stitched = webrtc_screen.ScreenGrabber({"x": 0, "y": 0, "width": 1, "height": 1}, displays=displays)
    solo = webrtc_screen.ScreenGrabber(displays[0])
    # Overview is still capped (the whole union does not get a 8K-wide stream).
    assert stitched.size == webrtc_screen.target_size(5352, 1110, pixel_scale=2.0)
    assert stitched.size[0] == 2560
    stitched.set_view({"x": 0, "y": 0, "width": 1512, "height": 982})
    assert stitched.size == solo.size == webrtc_screen.target_size(1512, 982, pixel_scale=2.0)
    assert stitched.size == (2462, 1600)
    # Source pixels per desktop point match the single-screen stream.
    assert abs(stitched.size[0] / 1512 - solo.size[0] / 1512) < 1e-9
    stitched.set_view(None)
    assert stitched.size[0] == 2560


def test_offer_all_screens_uses_union_geometry_and_displays():
    server = Mock()
    server.answer.return_value = {"sdp": "answer-sdp", "type": "answer", "width": 2560, "height": 600}
    host = _Host()
    host._webrtc_server = server
    screens = [
        {"screen_number": 1, "geometry": {"x": 0, "y": 0, "width": 1512, "height": 982}},
        {"screen_number": 2, "geometry": {"x": -1920, "y": -50, "width": 1920, "height": 1080}},
        {"screen_number": 3, "geometry": {"x": 1512, "y": -80, "width": 1920, "height": 1080}},
    ]
    host._get_screens_list = Mock(return_value=screens)
    host._handle_remote_control_command({
        "command": "webrtc_offer", "request_id": "r-all",
        "data": {"sdp": "offer-sdp", "type": "offer", "all_screens": True, "screen_number": 0, "session_id": "abc"},
    })
    args, kwargs = server.answer.call_args
    assert args[0] == "offer-sdp"
    assert args[1] == "offer"
    assert args[2] == {"x": -1920, "y": -80, "width": 5352, "height": 1110}
    assert args[3] == "abc"
    assert kwargs["displays"] == [s["geometry"] for s in screens]
    assert kwargs["ice_servers"] is None


def test_screenshot_stream_all_screens_sends_combined_frame():
    host = _Host()
    host.binaries = []
    host._send_websocket_binary = lambda data: host.binaries.append(data)
    host._capture_all_screens_screenshot = Mock(return_value={"image_data": b"WEBPFAKE", "screen_number": 0})
    host._handle_remote_control_command({
        "command": "screenshot_stream", "request_id": "s1",
        "data": {"all_screens": True},
    })
    assert host.binaries and host.binaries[0][:2] == b"\x00\x00"
    assert host.binaries[0][2:] == b"WEBPFAKE"


def test_capture_all_screens_composites_mocked_images():
    from PIL import Image

    host = _Host()
    screens = [
        {"screen_number": 1, "geometry": {"x": 0, "y": 0, "width": 10, "height": 8}},
        {"screen_number": 2, "geometry": {"x": 12, "y": 2, "width": 6, "height": 4}},
    ]
    host._get_screens_list = Mock(return_value=screens)

    def fake_capture(number, draw_cursor=True):
        if number == 1:
            return Image.new("RGB", (10, 8), (255, 0, 0))
        return Image.new("RGB", (6, 4), (0, 0, 255))

    host._capture_screen_pil_image = fake_capture
    result = host._capture_all_screens_screenshot()
    assert result["screen_number"] == 0
    assert result["geometry"] == {"x": 0, "y": 0, "width": 18, "height": 8}
    assert result["format"] == "webp"
    assert result["image_data"][:4] == b"RIFF"



def test_benign_ice_close_is_ignored_by_loop_handler():
    class InvalidStateError(Exception):
        pass

    benign = InvalidStateError("RTCIceTransport is closed")
    assert webrtc_screen.is_benign_ice_close(benign) is True
    assert webrtc_screen.is_benign_ice_close(RuntimeError("RTCIceTransport is closed")) is False
    assert webrtc_screen.is_benign_ice_close(None) is False

    seen = []

    class _Loop:
        def default_exception_handler(self, context):
            seen.append(context)

    loop = _Loop()
    webrtc_screen.webrtc_loop_exception_handler(loop, {"exception": benign})
    assert seen == []
    other = {"exception": RuntimeError("TURN TransactionFail")}
    webrtc_screen.webrtc_loop_exception_handler(loop, other)
    assert seen == [other]


def test_parse_cursor_overlay_reads_enabled_flag():
    assert webrtc_screen.parse_cursor_overlay('{"command": "cursor_overlay", "enabled": true}') is True
    assert webrtc_screen.parse_cursor_overlay('{"command": "cursor_overlay", "enabled": false}') is False
    assert webrtc_screen.parse_cursor_overlay('{"command": "viewport", "x": 0, "y": 0, "width": 10, "height": 10}') is None


def test_set_view_noop_when_unchanged(monkeypatch):
    monkeypatch.setattr(webrtc_screen.ScreenGrabber, "_pixel_scale", lambda self: 2.0)
    grabber = webrtc_screen.ScreenGrabber({"x": 0, "y": 0, "width": 1512, "height": 982})
    first = grabber.size
    grabber.set_view(None)
    assert grabber.size == first
    grabber.set_view({"x": 0, "y": 0, "width": 800, "height": 600})
    cropped = grabber.size
    assert cropped != first
    grabber.size = (2, 2)  # would stick if set_view wrongly no-ops on the same rect after a size change
    grabber.set_view({"x": 0, "y": 0, "width": 800, "height": 600})
    assert grabber.size == cropped


def test_overview_composite_uses_output_size(monkeypatch):
    """The unzoomed stitch is composited at the encoded size, not a full-Retina union."""
    import numpy as np

    displays = [
        {"x": 0, "y": 0, "width": 1512, "height": 982},
        {"x": -1920, "y": -50, "width": 1920, "height": 1080},
        {"x": 1512, "y": -80, "width": 1920, "height": 1080},
    ]
    monkeypatch.setattr(webrtc_screen.ScreenGrabber, "_pixel_scale", lambda self: 2.0)
    monkeypatch.setattr(webrtc_screen.ScreenGrabber, "_pixel_scale_for", lambda self, geo: 2.0)

    def grab_one(self, geometry):
        # Pretend each display is captured at Retina, like CGDisplayCreateImage.
        w, h = geometry["width"] * 2, geometry["height"] * 2
        return np.zeros((h, w, 4), np.uint8), "bgra"

    monkeypatch.setattr(webrtc_screen.ScreenGrabber, "_grab_one", grab_one)
    grabber = webrtc_screen.ScreenGrabber({"x": 0, "y": 0, "width": 1, "height": 1}, displays=displays)
    raw, fmt = grabber._grab_raw()
    assert fmt == "bgra"
    assert raw.shape[1] == 2560
    assert abs(raw.shape[0] - grabber.size[1]) <= 2
    # A full-Retina union would be 10704 x 2220; that path is what made the overview hitch.
    assert raw.shape[1] * raw.shape[0] < (10704 * 2220) // 4


def test_draw_pointer_skipped_when_local_cursor(monkeypatch):
    import numpy as np

    monkeypatch.setattr(webrtc_screen.ScreenGrabber, "_pixel_scale", lambda self: 1.0)
    grabber = webrtc_screen.ScreenGrabber({"x": 0, "y": 0, "width": 100, "height": 80})
    monkeypatch.setattr(grabber, "_pointer", lambda: (10, 10))
    frame = np.zeros((80, 100, 4), np.uint8)
    grabber.draw_pointer(frame, "bgra")
    assert frame[10, 10, :3].sum() > 0  # burned-in fallback
    frame[:] = 0
    grabber.set_local_cursor(True)
    grabber.draw_pointer(frame, "bgra")
    assert frame.sum() == 0


def test_instant_move_posts_quartz_mouse_moved(monkeypatch):
    quartz = _FakeQuartz()
    monkeypatch.setitem(sys.modules, "Quartz", quartz)
    monkeypatch.setattr(remote_control, "pyautogui", Mock())
    monkeypatch.setattr(remote_control.platform, "system", lambda: "Darwin")
    host = _Host()
    host._get_screens_list = lambda: [
        {"screen_number": 1, "geometry": {"x": 0, "y": 0, "width": 1512, "height": 982}},
        {"screen_number": 2, "geometry": {"x": -1920, "y": -50, "width": 1920, "height": 1080}},
    ]
    host._move_mouse_to(100, 200, 1, instant=True)
    host._move_mouse_to(-100, 10, 2, instant=True)
    assert [e["kind"] for e in quartz.posted] == ["kCGEventMouseMoved", "kCGEventMouseMoved"]
    assert quartz.posted[0]["point"] == (100, 200)
    assert quartz.posted[1]["point"] == (-100, 10)
    # Instant Quartz path must not also call pyautogui (the hitch at display seams).
    remote_control.pyautogui.moveTo.assert_not_called()


def test_publish_whip_creates_answer_and_tears_down_on_close(monkeypatch):
    from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription

    posted = []
    deleted = []
    monkeypatch.setattr(webrtc_screen, "screen_capture_allowed", lambda: True)

    async def fake_whip_exchange(offer_sdp):
        peer = RTCPeerConnection(configuration=RTCConfiguration(iceServers=[]))
        await peer.setRemoteDescription(RTCSessionDescription(sdp=offer_sdp, type="offer"))
        answer = await peer.createAnswer()
        await peer.setLocalDescription(answer)
        answer_sdp = peer.localDescription.sdp
        await peer.close()
        return answer_sdp

    def fake_post(url, data=None, headers=None, timeout=15):
        posted.append((url, data.decode("utf-8"), dict(headers or {})))
        answer_sdp = asyncio.run(fake_whip_exchange(data.decode("utf-8")))
        return types.SimpleNamespace(
            status_code=201,
            text=answer_sdp,
            headers={"Location": "/api/remote/sfu/whip?channel=chan1"},
        )

    def fake_delete(url, headers=None, timeout=3):
        deleted.append((url, dict(headers or {})))
        return types.SimpleNamespace(status_code=200)

    monkeypatch.setattr("requests.post", fake_post)
    monkeypatch.setattr("requests.delete", fake_delete)

    server = webrtc_screen.WebRTCScreenServer(Mock(), grabber_factory=_SyntheticGrabber, stun_urls=[])
    res = server.publish_whip(
        "https://decisions.tensology.com/api/remote/sfu/whip?channel=chan1",
        {"X-Decisions-SFU-Token": "tok-1"},
        {"width": 1280, "height": 800},
        "sfu_chan1",
    )
    assert res["transport"] == "sfu"
    assert res["sdp"] is True
    assert res["width"] == 1280 and res["height"] == 800
    assert len(posted) == 1
    assert posted[0][2]["X-Decisions-SFU-Token"] == "tok-1"
    assert server.close("sfu_chan1") is True
    assert len(deleted) == 1
    assert "channel=chan1" in deleted[0][0]


def test_dispatch_webrtc_sfu_start_and_stop(monkeypatch):
    host = _Host()
    host._get_screens_list = lambda: [
        {"screen_number": 1, "geometry": {"x": 0, "y": 0, "width": 1280, "height": 800}},
    ]
    fake_server = Mock()
    fake_server.publish_whip.return_value = {"success": True, "transport": "sfu", "sdp": True}
    fake_server.close.return_value = True
    monkeypatch.setattr(host, "_webrtc_screen_server", lambda: fake_server)

    host._dispatch_webrtc({
        "command": "webrtc_sfu_start",
        "request_id": "req-sfu-1",
        "data": {
            "whip_url": "https://decisions.tensology.com/api/remote/sfu/whip?channel=c1",
            "sfu_token": "jwt-sfu",
            "session_id": "sfu_c1",
            "screen_number": 1,
            "quality": "balanced",
            "fps": 15,
        },
    })
    assert host.responses[-1]["data"] == {"success": True, "transport": "sfu", "sdp": True, "screen_number": 1, "all_screens": False}
    fake_server.publish_whip.assert_called_once()
    assert fake_server.publish_whip.call_args.args[1] == {"X-Decisions-SFU-Token": "jwt-sfu"}

    host._dispatch_webrtc({
        "command": "webrtc_sfu_stop",
        "request_id": "req-sfu-2",
        "data": {"session_id": "sfu_c1"},
    })
    fake_server.close.assert_called_once_with("sfu_c1")
    assert host.responses[-1]["data"] == {"success": True, "closed": True}


def test_relay_scroll_and_right_click_mouse_commands(monkeypatch):
    from distr.core.integrations.telegram import remote_control_commands_mixin as rcm

    quartz = _FakeQuartz()
    monkeypatch.setitem(sys.modules, "Quartz", quartz)
    monkeypatch.setattr(rcm, "pyautogui", Mock())
    monkeypatch.setattr(rcm.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(remote_control.platform, "system", lambda: "Darwin")

    host = _Host()
    host._get_screens_list = lambda: [
        {"screen_number": 1, "geometry": {"x": 0, "y": 0, "width": 1280, "height": 800}},
    ]

    host._handle_remote_control_command({
        "command": "mouse_down",
        "request_id": "m1",
        "data": {"x": 200, "y": 300, "screen_number": 1, "button": "right", "instant": True},
    })
    host._handle_remote_control_command({
        "command": "mouse_up",
        "request_id": "m2",
        "data": {"button": "right"},
    })
    host._handle_remote_control_command({
        "command": "scroll",
        "request_id": "m3",
        "data": {"dx": 4, "dy": -32},
    })

    kinds = [e["kind"] for e in quartz.posted]
    assert kinds == [
        "kCGEventMouseMoved",
        "kCGEventRightMouseDown",
        "kCGEventRightMouseUp",
        "scroll",
    ]
    assert (quartz.posted[3]["dy"], quartz.posted[3]["dx"]) == (-32, 4)


def test_darwin_keys_use_quartz_without_osascript(monkeypatch):
    from distr.core.integrations.telegram import remote_control_input_mixin as rim

    quartz = _FakeQuartz()
    monkeypatch.setitem(sys.modules, "Quartz", quartz)
    monkeypatch.setattr(rim, "pyautogui", Mock())
    monkeypatch.setattr(rim.platform, "system", lambda: "Darwin")
    sub_mock = Mock(side_effect=AssertionError("osascript subprocess should not be called"))
    monkeypatch.setattr(rim.subprocess, "run", sub_mock)

    host = _Host()
    assert host._press_key("enter", take_screenshot=False) is True
    assert host._press_key("up", take_screenshot=False) is True
    assert host._press_key_combination(["command", "v"], take_screenshot=False) is True
    assert host._press_key_combination(["shift", "enter"], take_screenshot=False) is True

    key_events = [(e["keycode"], e["is_down"], e["flags"]) for e in quartz.posted]
    assert key_events == [
        (36, True, 0), (36, False, 0),
        (126, True, 0), (126, False, 0),
        (9, True, quartz.kCGEventFlagMaskCommand), (9, False, quartz.kCGEventFlagMaskCommand),
        (36, True, quartz.kCGEventFlagMaskShift), (36, False, quartz.kCGEventFlagMaskShift),
    ]
    sub_mock.assert_not_called()


def test_clipboard_sync_commands_and_no_ack_coalescing(monkeypatch):
    from distr.core.integrations.telegram import remote_control_commands_mixin as rcm
    from distr.core.integrations.telegram import remote_control_input_mixin as rim

    quartz = _FakeQuartz()
    monkeypatch.setitem(sys.modules, "Quartz", quartz)
    monkeypatch.setattr(rcm.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(rim.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(rim, "pyautogui", Mock())
    clipboard_box = {"text": "initial"}
    monkeypatch.setattr(_Host, "_get_remote_clipboard_text", lambda self: clipboard_box["text"])
    monkeypatch.setattr(_Host, "_set_remote_clipboard_text", lambda self, t: clipboard_box.update({"text": t}) or True)

    host = _Host()
    host._get_screens_list = lambda: [
        {"screen_number": 1, "geometry": {"x": 0, "y": 0, "width": 1280, "height": 800}},
    ]
    host._handle_remote_control_command({
        "command": "set_clipboard",
        "request_id": "c1",
        "data": {"text": "copied from omarchy"},
    })
    assert clipboard_box["text"] == "copied from omarchy"
    assert host.responses[-1]["data"] == {"success": True}

    clipboard_box["text"] = "copied on mac"
    host._handle_remote_control_command({
        "command": "get_clipboard",
        "request_id": "c2",
        "data": {},
    })
    assert host.responses[-1]["data"] == {"success": True, "clipboard_text": "copied on mac"}

    host._handle_remote_control_command({
        "command": "key_copy",
        "request_id": "c3",
        "data": {"sync_clipboard": True, "take_screenshot": False},
    })
    assert host.responses[-1]["data"] == {"success": True, "clipboard_text": "copied on mac"}

    before = len(host.responses)
    host._handle_remote_control_command({
        "command": "mouse_move",
        "request_id": "mm1",
        "data": {"x": 50, "y": 60, "screen_number": 1, "instant": True, "no_ack": True},
    })
    assert len(host.responses) == before

    # Worker coalesces rapid mouse_move bursts cleanly and executes click afterwards.
    executed = []
    done = threading.Event()
    monkeypatch.setattr(host, "_handle_remote_control_command", lambda d: (
        executed.append((d["command"], d.get("data", {}).get("x"))),
        done.set() if d["command"] == "mouse_down" else None,
    ))
    for x in (10, 20, 30, 40):
        host._enqueue_fast_input({"command": "mouse_move", "data": {"x": x, "y": 10}})
    host._enqueue_fast_input({"command": "mouse_down", "data": {"x": 40, "y": 10}})
    assert done.wait(timeout=2.0)
    assert executed[-1] == ("mouse_down", 40)
    moves = [x for cmd, x in executed if cmd == "mouse_move"]
    assert moves and moves[-1] == 40


def test_switch_screen_swaps_grabber_in_place():
    made = []

    def make_grabber(geo, displays=None):
        g = _SyntheticGrabber(geo)
        g.geometry = dict(geo)
        g.displays = displays
        g.max_sizes = []
        g.local_cursors = []
        g.set_max_size = lambda w, h: g.max_sizes.append((w, h))
        g.set_local_cursor = lambda enabled: g.local_cursors.append(bool(enabled))
        g.pointer_position = lambda: {"x": geo["x"] + 15, "y": geo["y"] + 25}
        made.append(g)
        return g

    server = webrtc_screen.WebRTCScreenServer(lambda _msg: None, grabber_factory=make_grabber)
    track = webrtc_screen._make_track(make_grabber({"x": 0, "y": 0, "width": 1280, "height": 800}), server._executor)
    server._active_quality = "balanced"
    server._active_local_cursor = True
    server._session = ("s1", Mock(), Mock(), track, None)

    res = server.switch_screen({"x": 1280, "y": 0, "width": 1920, "height": 1080})
    assert res["switched"] is True
    assert res["width"] == 1920 and res["height"] == 1080
    assert res["pointer"] == {"x": 1295, "y": 25}
    assert track.current_grabber is made[-1]
    assert made[-1].local_cursors == [True]
    assert made[-1].max_sizes == [webrtc_screen.quality_preset("balanced")["max_width"] and (
        webrtc_screen.quality_preset("balanced")["max_width"],
        webrtc_screen.quality_preset("balanced")["max_height"],
    )]


def test_set_active_screen_command_switches_and_warps_pointer():
    fake_server = Mock()
    fake_server.switch_screen.return_value = {"switched": True, "width": 1512, "height": 982, "pointer": {"x": 200, "y": 200}}
    host = _host_with_server(fake_server)
    moved = []
    host._move_mouse_to = lambda x, y, screen_number, instant=False: moved.append((x, y, screen_number, instant))

    host._handle_remote_control_command({
        "command": "set_active_screen",
        "request_id": "sw1",
        "data": {"screen_number": 2, "all_screens": False},
    })
    fake_server.switch_screen.assert_called_once_with(
        {"x": 1920, "y": 0, "width": 1512, "height": 982},
        displays=None,
        quality=None,
    )
    assert moved == [(1920 + 1512 // 2, 982 // 2, 2, True)]
    assert host.responses[-1]["data"]["screen_number"] == 2
    assert host.responses[-1]["data"]["all_screens"] is False


def test_desktop_pointer_move_emits_sync_and_switches_screen(monkeypatch):
    fake_server = Mock()
    fake_server.switch_screen.return_value = {"switched": True, "width": 1512, "height": 982}
    host = _host_with_server(fake_server)
    host._active_remote_screen = {"screen_number": 1, "all_screens": False}
    host._last_remote_input_ts = 0.0

    clock = {"now": 100.0}
    monkeypatch.setattr(remote_control.time, "monotonic", lambda: clock["now"])

    # Physical desktop mouse moves onto Screen 2 -> emits pointer sync immediately
    host._on_webrtc_pointer_frame({"x": 2100, "y": 300})
    pointer_msgs = [m for m in host.responses if m.get("type") == "remote_pointer_sync"]
    assert len(pointer_msgs) == 1
    assert pointer_msgs[0]["screen_number"] == 2

    # 300ms later still on Screen 2 -> switches stream in-place and notifies viewers
    clock["now"] = 100.3
    host._desktop_switch_inflight = True
    host._switch_screen_from_desktop({"screen_number": 2, "geometry": {"x": 1920, "y": 0, "width": 1512, "height": 982}})
    screen_msgs = [m for m in host.responses if m.get("type") == "remote_screen_state"]
    assert len(screen_msgs) == 1
    assert screen_msgs[0] == {
        "type": "remote_screen_state",
        "screen_number": 2,
        "all_screens": False,
        "source": "desktop",
    }
    assert host._active_remote_screen == {"screen_number": 2, "all_screens": False}


def test_explicit_left_and_right_click_enforcement_and_flag_clearing(monkeypatch):
    from distr.core.integrations.telegram import remote_control_commands_mixin as rcm
    from distr.core.integrations.telegram import remote_control_input_mixin as rim
    from distr.core.integrations.telegram import remote_control_screen_mixin as rsm

    quartz = _FakeQuartz()
    monkeypatch.setitem(sys.modules, "Quartz", quartz)
    for mod in (remote_control, rcm, rim, rsm):
        monkeypatch.setattr(mod, "pyautogui", Mock())
        monkeypatch.setattr(mod.platform, "system", lambda: "Darwin")

    host = _Host()
    host._get_screens_list = lambda: [
        {"screen_number": 1, "geometry": {"x": 0, "y": 0, "width": 1280, "height": 800}},
    ]

    # Simulate a Ctrl combo (which posts Control flags) followed by a left click:
    # the left click must clear modifier flags so macOS cannot turn it into a right click.
    assert host._press_key_combination(["ctrl", "c"], take_screenshot=False) is True
    quartz.posted.clear()

    host._apply_webrtc_input({"command": "mouse_down", "x": 150, "y": 250, "screen_number": 1, "button": "left"})
    host._apply_webrtc_input({"command": "mouse_up", "x": 150, "y": 250, "screen_number": 1, "button": "left"})

    assert [(e["kind"], e["button"], e["flags"]) for e in quartz.posted] == [
        ("kCGEventMouseMoved", 0, 0),
        ("kCGEventLeftMouseDown", "kCGMouseButtonLeft", 0),
        ("kCGEventLeftMouseDragged", "kCGMouseButtonLeft", 0),
        ("kCGEventLeftMouseUp", "kCGMouseButtonLeft", 0),
    ]

    # Explicit right click posts kCGEventRightMouseDown/Up with flags=0.
    quartz.posted.clear()
    host._apply_webrtc_input({"command": "mouse_down", "x": 300, "y": 400, "screen_number": 1, "button": "right"})
    host._apply_webrtc_input({"command": "mouse_up", "x": 300, "y": 400, "screen_number": 1, "button": "right"})

    assert [(e["kind"], e["button"], e["flags"]) for e in quartz.posted] == [
        ("kCGEventMouseMoved", 0, 0),
        ("kCGEventRightMouseDown", "kCGMouseButtonRight", 0),
        ("kCGEventRightMouseDragged", "kCGMouseButtonRight", 0),
        ("kCGEventRightMouseUp", "kCGMouseButtonRight", 0),
    ]

    # If a right mouse_down loses its mouse_up, the next left mouse_down must release
    # 'right' first (without dragging right) and then press 'left'.
    quartz.posted.clear()
    host._apply_webrtc_input({"command": "mouse_down", "x": 200, "y": 200, "screen_number": 1, "button": "right"})
    quartz.posted.clear()
    host._apply_webrtc_input({"command": "mouse_down", "x": 500, "y": 500, "screen_number": 1, "button": "left"})

    assert [(e["kind"], e["button"], e["flags"]) for e in quartz.posted] == [
        ("kCGEventRightMouseUp", "kCGMouseButtonRight", 0),
        ("kCGEventMouseMoved", 0, 0),
        ("kCGEventLeftMouseDown", "kCGMouseButtonLeft", 0),
    ]
    assert host._webrtc_button_held == "left"


def test_relay_left_right_click_and_button_normalization(monkeypatch):
    from distr.core.integrations.telegram import remote_control_commands_mixin as rcm
    from distr.core.integrations.telegram import remote_control_input_mixin as rim
    from distr.core.integrations.telegram import remote_control_screen_mixin as rsm

    quartz = _FakeQuartz()
    monkeypatch.setitem(sys.modules, "Quartz", quartz)
    for mod in (remote_control, rcm, rim, rsm):
        monkeypatch.setattr(mod, "pyautogui", Mock())
        monkeypatch.setattr(mod.platform, "system", lambda: "Darwin")

    host = _Host()
    host._get_screens_list = lambda: [
        {"screen_number": 1, "geometry": {"x": 0, "y": 0, "width": 1280, "height": 800}},
    ]

    assert host._normalize_mouse_button("left") == "left"
    assert host._normalize_mouse_button("RIGHT") == "right"
    assert host._normalize_mouse_button("middle") == "middle"
    assert host._normalize_mouse_button("bogus") == "left"
    assert host._normalize_mouse_button(None) == "left"

    # Relay right_click + left_click + unknown button on mouse_down
    host._handle_remote_control_command({
        "command": "left_click",
        "request_id": "lc1",
        "data": {"take_screenshot": False},
    })
    host._handle_remote_control_command({
        "command": "right_click",
        "request_id": "rc1",
        "data": {"take_screenshot": False},
    })
    host._handle_remote_control_command({
        "command": "mouse_down",
        "request_id": "md1",
        "data": {"x": 20, "y": 30, "screen_number": 1, "button": "right", "instant": True},
    })
    host._handle_remote_control_command({
        "command": "mouse_down",
        "request_id": "md2",
        "data": {"x": 40, "y": 50, "screen_number": 1, "button": "unexpected", "instant": True},
    })

    assert [(e["kind"], e["button"], e["flags"]) for e in quartz.posted] == [
        ("kCGEventLeftMouseDown", "kCGMouseButtonLeft", 0),
        ("kCGEventLeftMouseUp", "kCGMouseButtonLeft", 0),
        ("kCGEventRightMouseDown", "kCGMouseButtonRight", 0),
        ("kCGEventRightMouseUp", "kCGMouseButtonRight", 0),
        ("kCGEventMouseMoved", 0, 0),
        ("kCGEventRightMouseDown", "kCGMouseButtonRight", 0),
        ("kCGEventRightMouseUp", "kCGMouseButtonRight", 0),
        ("kCGEventMouseMoved", 0, 0),
        ("kCGEventLeftMouseDown", "kCGMouseButtonLeft", 0),
    ]
    assert host._webrtc_button_held == "left"





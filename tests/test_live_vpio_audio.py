"""Decisions Live routed through the macOS VPIO (AEC) helper, and main voice pause/resume around Live."""

from __future__ import annotations

import asyncio
import os
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from distr.gui.oracle import live_vpio_audio as lva

FAKE_HELPER = r'''
import os, struct, sys, threading, time
LOG = os.environ.get("FAKE_VPIO_LOG")
lock = threading.Lock()
running = True

def log(line):
    if LOG:
        with lock, open(LOG, "a") as f:
            f.write(line + "\n")

def send(t, payload):
    sys.stdout.buffer.write(struct.pack("<BI", t, len(payload)) + payload)
    sys.stdout.buffer.flush()

def reader():
    global running
    while True:
        hdr = sys.stdin.buffer.read(5)
        if len(hdr) < 5:
            break
        t, n = struct.unpack("<BI", hdr)
        body = sys.stdin.buffer.read(n) if n else b""
        if t == 0x01:
            s = np_count = len(body) // 2
            log("SPK %d" % s)
        elif t == 0x02:
            log("FLUSH")
        elif t == 0x04:
            log("QUIT")
            break
    running = False
    os._exit(0)

log("ARGS " + " ".join(sys.argv[1:]))
send(0x02, b'{"status":"ready","sample_rate":48000}')
threading.Thread(target=reader, daemon=True).start()
i = 0
while running:
    frame = (np.arange(960) % 100).astype("<i2").tobytes()
    send(0x01, frame)
    i += 1
    if i % 5 == 0:
        send(0x03, struct.pack("<3f", 0.0, 0.0, 0.0))
    time.sleep(0.02)
'''


@pytest.fixture
def fake_helper(tmp_path):
    script = tmp_path / "fake_vpio_helper.py"
    script.write_text("import numpy as np\n" + FAKE_HELPER)
    log = tmp_path / "fake.log"

    def popen(args, **kwargs):
        env = dict(os.environ, FAKE_VPIO_LOG=str(log))
        return subprocess.Popen([sys.executable, str(script), *args[1:]], env=env, **kwargs)

    return popen, log


def _log_lines(log: Path):
    return log.read_text().splitlines() if log.exists() else []


def _wait(pred, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


# ---------------------------------------------------------------- framing / rates


def test_packet_framing_matches_helper_protocol():
    pkt = lva.pack_packet(lva.MSG_AUDIO, b"\x01\x02")
    assert pkt[:5] == struct.pack("<BI", 0x01, 2) and pkt[5:] == b"\x01\x02"
    assert lva.pack_packet(lva.MSG_FLUSH) == b"\x02\x00\x00\x00\x00"
    assert lva.pack_packet(lva.MSG_QUIT) == b"\x04\x00\x00\x00\x00"
    assert lva.VPIO_SAMPLE_RATE == 48_000


def test_playback_24k_to_helper_48k_doubles_samples_continuously():
    conv = lva.Pcm16StreamConverter(24_000, 48_000)
    t = np.arange(2400) / 24000.0
    tone = (np.sin(2 * np.pi * 440 * t) * 10000).astype(np.int16)
    out = b"".join(conv.process(tone[i : i + 240].tobytes()) for i in range(0, 2400, 240))
    samples = np.frombuffer(out, dtype=np.int16)
    assert abs(len(samples) - 2 * 2400) <= 4
    # Smooth upsampling: no large jumps between adjacent output samples of a 440 Hz tone.
    assert np.abs(np.diff(samples.astype(int))).max() < 1500


def test_mic_helper_48k_to_live_16k_thirds_samples_and_keeps_tone():
    conv = lva.Pcm16StreamConverter(48_000, 16_000)
    total_in = 0
    out = b""
    for k in range(50):  # 50 x 20 ms helper frames = 1 s
        t = (np.arange(960) + k * 960) / 48000.0
        frame = (np.sin(2 * np.pi * 1000 * t) * 8000).astype(np.int16).tobytes()
        total_in += 960
        out += conv.process(frame)
    samples = np.frombuffer(out, dtype=np.int16)
    assert abs(len(samples) - total_in // 3) <= 3
    spectrum = np.abs(np.fft.rfft(samples[100:-100].astype(float)))
    peak_hz = np.fft.rfftfreq(len(samples[100:-100]), 1 / 16000.0)[int(np.argmax(spectrum))]
    assert abs(peak_hz - 1000) < 30


# ---------------------------------------------------------------- adapter with fake helper


def test_adapter_starts_helper_with_voice_processing_and_receives_mic(fake_helper):
    popen, log = fake_helper
    d = lva.LiveVpioDuplex(input_device="MacBook Pro Microphone", output_device="System Default",
                           helper_binary="helper", popen=popen)
    d.start()
    try:
        assert "--voice-processing" in d.helper_args
        assert d.helper_args[d.helper_args.index("--input-device") + 1] == "MacBook Pro Microphone"
        assert "--output-device" not in d.helper_args
        assert _wait(lambda: d.mic_frames >= 5)
        assert _wait(lambda: d.ready_info is not None)
        assert "48000" in d.ready_info
        frame = d.read_mic_frame(1.0)
        assert frame is not None and len(frame) == 1920
        assert _wait(lambda: any(l.startswith("ARGS") and "--voice-processing" in l for l in _log_lines(log)))
    finally:
        d.close()
    assert not d.is_alive


def test_playback_write_flush_and_clean_quit(fake_helper):
    popen, log = fake_helper
    d = lva.LiveVpioDuplex(helper_binary="helper", popen=popen)
    sink = lva.LiveVpioOutputSink(d)
    sink.start()
    proc = d._proc
    pcm24 = (np.sin(np.arange(2400) / 5.0) * 5000).astype(np.int16).tobytes()
    sink.write(pcm24)
    assert _wait(lambda: any(l.startswith("SPK") for l in _log_lines(log)))
    spk = sum(int(l.split()[1]) for l in _log_lines(log) if l.startswith("SPK"))
    assert abs(spk - 4800) <= 8  # 0.1 s at 24 kHz -> 0.1 s at 48 kHz
    sink.flush()
    assert _wait(lambda: "FLUSH" in _log_lines(log))
    sink.close()  # last user -> helper quits
    assert _wait(lambda: proc.poll() is not None)
    assert proc.returncode == 0
    assert "QUIT" in _log_lines(log)
    sink.close()  # idempotent


def test_mic_and_sink_share_one_helper_until_both_release(fake_helper):
    popen, _ = fake_helper
    d = lva.LiveVpioDuplex(helper_binary="helper", popen=popen)
    sink = lva.LiveVpioOutputSink(d)
    sink.start()
    pid = d.pid
    stop = threading.Event()
    got: list[bytes] = []

    async def consume():
        async for chunk in lva.LiveVpioMicStream(d)(SimpleNamespace(device_id=""), stop):
            got.append(chunk)
            if len(got) >= 5:
                stop.set()

    asyncio.run(consume())
    assert got and all(len(c) % 2 == 0 for c in got)
    # ~20 ms at 48k (960 samples) -> ~20 ms at 16k (320 samples = 640 bytes)
    assert abs(len(got[-1]) - 640) <= 4
    assert d.pid == pid and d.is_alive  # mic released, sink still holds the helper
    proc = d._proc
    sink.close()
    assert _wait(lambda: proc.poll() is not None)


def test_silent_mode_mic_only_never_writes_playback(fake_helper):
    popen, log = fake_helper
    d = lva.LiveVpioDuplex(helper_binary="helper", popen=popen)
    stop = threading.Event()
    got = []

    async def consume():
        async for chunk in d.mic_stream(stop):
            got.append(chunk)
            if len(got) >= 3:
                stop.set()

    asyncio.run(consume())
    proc = d._proc
    assert got
    assert _wait(lambda: proc.poll() is not None)
    assert not any(l.startswith("SPK") for l in _log_lines(log))


# ---------------------------------------------------------------- bridge routing / fallback


def _bridge(**kw):
    from distr.gui.oracle.live_runtime import LiveDesktopRuntimeBridge

    return LiveDesktopRuntimeBridge(**kw)


def test_bridge_uses_vpio_when_available_and_defaults_in_use(monkeypatch):
    from distr.gui.oracle import live_runtime as lr

    monkeypatch.setattr(lva, "vpio_helper_available", lambda: True)
    b = _bridge(speak_replies=True)
    sel = SimpleNamespace(microphone=SimpleNamespace(device_id="Mic A", name="Mic A"), output_device="Spk B")
    d = b._prepare_vpio_duplex(sel)
    assert isinstance(d, lva.LiveVpioDuplex)
    assert d.input_device == "Mic A" and d.output_device == "Spk B"
    assert d._proc is None  # not spawned until mic/sink starts
    b._close_vpio_duplex()


def test_bridge_falls_back_to_sounddevice_when_vpio_unavailable(monkeypatch):
    monkeypatch.setattr(lva, "vpio_helper_available", lambda: False)
    b = _bridge()
    sel = SimpleNamespace(microphone=SimpleNamespace(device_id="", name=""), output_device="")
    assert b._prepare_vpio_duplex(sel) is None
    assert b._mic_stream_factory.__name__ == "_default_mic_stream"


def test_bridge_keeps_injected_fake_streams(monkeypatch):
    monkeypatch.setattr(lva, "vpio_helper_available", lambda: True)

    async def fake_mic(mic, flag):
        if False:
            yield b""

    b = _bridge(mic_stream_factory=fake_mic)
    sel = SimpleNamespace(microphone=None, output_device="")
    assert b._prepare_vpio_duplex(sel) is None

    b2 = _bridge(speak_replies=True, audio_output_sink_factory=lambda: object())
    assert b2._prepare_vpio_duplex(sel) is None


def test_vpio_unavailable_off_macos(monkeypatch):
    monkeypatch.setattr(lva.sys, "platform", "linux")
    assert lva.vpio_helper_available() is False


# ---------------------------------------------------------------- main pipeline pause / resume


class _FakeTransport:
    def __init__(self):
        self.calls = []

    async def suspend_for_live(self):
        self.calls.append("suspend")
        return True

    async def resume_after_live(self, restart=True):
        self.calls.append(("resume", restart))


class _LoopThread:
    def __enter__(self):
        self.loop = asyncio.new_event_loop()
        self.t = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.t.start()
        return self.loop

    def __exit__(self, *a):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.t.join(2)
        self.loop.close()


def _session(listening: bool, loop):
    import logging

    s = SimpleNamespace(
        is_listening=listening,
        is_hands_free=False,
        transport=_FakeTransport(),
        runner=SimpleNamespace(_loop=loop),
        logger=logging.getLogger("test"),
        llm_service=None,
    )
    return s


@pytest.mark.parametrize("was_listening", [True, False])
def test_agent_suspend_and_resume_preserve_prior_listening(monkeypatch, tmp_path, was_listening):
    from distr.core.agent import command_handler as ch

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(ch, "_cmd_interrupt_tts", lambda s, p: s.transport.calls.append("interrupt"))
    with _LoopThread() as loop:
        s = _session(was_listening, loop)
        ch._cmd_suspend_for_live(s, {"token": "abc"})
        assert s.is_listening is False
        assert "suspend" in s.transport.calls and "interrupt" in s.transport.calls
        assert ch._live_suspend_ack_path("abc").exists()
        # second suspend does not overwrite remembered state
        ch._cmd_suspend_for_live(s, {"token": "abc2"})
        ch._cmd_resume_after_live(s, {})
        assert s.is_listening is was_listening
        assert ("resume", True) in s.transport.calls
        # resume without suspend is a no-op
        before = list(s.transport.calls)
        ch._cmd_resume_after_live(s, {})
        assert s.transport.calls == before
    assert "suspend_for_live" in ch._COMMAND_MAP and "resume_after_live" in ch._COMMAND_MAP


class _Queue:
    def __init__(self):
        self.items = []

    def put(self, item, block=False):
        self.items.append(item)


def _menu_host(monkeypatch, start_exc=None):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import test_live_desktop_stream as tls

    return tls._live_menu_host(monkeypatch, start_exc=start_exc)


def _attach_queue(app, monkeypatch, tmp_path, ack=True):
    q = _Queue()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    orig_put = q.put

    def put(item, block=False):
        orig_put(item, block=block)
        if ack and item[0] == "suspend_for_live":
            p = tmp_path / ".decisions" / "cache" / f"live_voice_suspend_{item[1]['token']}.ack"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("ok")

    q.put = put
    monkeypatch.setattr(app, "agent_command_queue", q, raising=False)
    monkeypatch.setattr(app, "agent_process", None, raising=False)
    return q


def _cmds(q):
    return [c for c, _ in q.items if c in ("suspend_for_live", "resume_after_live")]


def test_menu_live_start_pauses_main_voice_and_stop_resumes(monkeypatch, tmp_path):
    app, host, notes = _menu_host(monkeypatch)
    q = _attach_queue(app, monkeypatch, tmp_path)
    try:
        host.live_desktop_action.trigger()
        app.processEvents()
        assert _cmds(q) == ["suspend_for_live"]
        assert host._live_main_voice_suspended is True
        host.live_desktop_action.trigger()
        app.processEvents()
        assert _cmds(q) == ["suspend_for_live", "resume_after_live"]
        assert host._live_main_voice_suspended is False
    finally:
        host._close_live_desktop_panel()
        host.close()


@pytest.mark.parametrize("kind", ["emergency_stop", "error", "closed", "display_lost"])
def test_menu_live_self_stop_resumes_main_voice(monkeypatch, tmp_path, kind):
    from distr.core.agent.services.s2s.gemini_live_duplex import LiveDuplexEvent

    app, host, notes = _menu_host(monkeypatch)
    q = _attach_queue(app, monkeypatch, tmp_path)
    try:
        host.live_desktop_action.trigger()
        app.processEvents()
        bridge = host._live_desktop_runtime
        bridge._running = False
        bridge.event_received.emit(LiveDuplexEvent(kind, {"message": "x"}))
        app.processEvents()
        bridge.event_received.emit(LiveDuplexEvent("closed", {}))
        app.processEvents()
        assert _cmds(q) == ["suspend_for_live", "resume_after_live"]
    finally:
        host._close_live_desktop_panel()
        host.close()


def test_menu_live_failed_start_resumes_main_voice(monkeypatch, tmp_path):
    app, host, notes = _menu_host(monkeypatch, start_exc=RuntimeError("nope"))
    q = _attach_queue(app, monkeypatch, tmp_path)
    try:
        host.live_desktop_action.trigger()
        app.processEvents()
        assert host.live_desktop_action.isChecked() is False
        assert _cmds(q) == ["suspend_for_live", "resume_after_live"]
    finally:
        host._close_live_desktop_panel()
        host.close()


def test_menu_live_oracle_close_resumes_main_voice(monkeypatch, tmp_path):
    app, host, notes = _menu_host(monkeypatch)
    q = _attach_queue(app, monkeypatch, tmp_path)
    try:
        host.live_desktop_action.trigger()
        app.processEvents()
        host._close_live_desktop_panel()
        assert _cmds(q) == ["suspend_for_live", "resume_after_live"]
    finally:
        host.close()


def test_menu_live_without_agent_queue_sends_nothing(monkeypatch):
    app, host, notes = _menu_host(monkeypatch)
    monkeypatch.setattr(app, "agent_command_queue", None, raising=False)
    try:
        host.live_desktop_action.trigger()
        app.processEvents()
        assert host.live_desktop_action.isChecked() is True
        assert getattr(host, "_live_main_voice_suspended", False) is False
    finally:
        host._close_live_desktop_panel()
        host.close()



# ---------------------------------------------------------------- real transport suspend/resume


class _FakeProc:
    def __init__(self):
        self.returncode = None
        self.stdin = None
        self.pid = 4242

    async def wait(self):
        self.returncode = 0
        return 0


def test_vpio_transport_suspend_releases_helper_and_blocks_respawn_until_resume():
    from distr.core.agent.macos_vpio_transport import MacOsVpioAudioTransport

    t = MacOsVpioAudioTransport.__new__(MacOsVpioAudioTransport)
    t._start_lock = asyncio.Lock()
    t._closing = False
    t._live_suspended = False
    t._proc = _FakeProc()
    t._stderr_task = None
    t._buffered_ms = 0.0
    spawned = []

    async def spawn():
        spawned.append(1)
        t._proc = _FakeProc()

    async def terminate():
        if t._proc is not None:
            t._proc.returncode = 0
        t._proc = None

    async def stop_input():
        t._input._task = None

    t._spawn_helper_locked = spawn
    t._terminate_helper_locked = terminate
    t._input = SimpleNamespace(_stop=stop_input, _started=True, _task=None, _pump=lambda: asyncio.sleep(0))
    t._output = SimpleNamespace(_finish_task=None)

    async def run():
        assert await t.suspend_for_live() is True
        assert t._proc is None and t._live_suspended
        await t._ensure_helper_started()  # e.g. a TTS StartFrame while Live runs
        await t._restart_helper()
        assert spawned == [] and t._proc is None
        await t.resume_after_live(restart=True)
        assert spawned == [1] and not t._live_suspended and t._proc is not None
        if t._input._task is not None:
            t._input._task.cancel()

    asyncio.run(run())


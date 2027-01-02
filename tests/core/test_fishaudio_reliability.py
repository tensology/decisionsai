"""Fish Audio TTS reliability: warm sessions, timeouts, keepalive, first-audio budget.

All servers are local fakes. No live Fish Audio calls.
"""

from __future__ import annotations

import asyncio
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import msgpack
import pytest
import websockets

from distr.core.agent.services.tts import fishaudio_client as fc


class _SlowOrTimeoutHandler(BaseHTTPRequestHandler):
    delay_s = 0.0
    hang = False
    hits = 0

    def log_message(self, format, *args):  # noqa: A003
        return

    def do_POST(self):  # noqa: N802
        type(self).hits += 1
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        if self.hang:
            time.sleep(30)
            return
        if self.delay_s:
            time.sleep(self.delay_s)
        body = b"RIFF" + b"\x00" * 64
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def fake_http_server():
    _SlowOrTimeoutHandler.delay_s = 0.0
    _SlowOrTimeoutHandler.hang = False
    _SlowOrTimeoutHandler.hits = 0
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SlowOrTimeoutHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def test_http_session_is_reused_across_tts_calls(monkeypatch, fake_http_server):
    host, port = fake_http_server.server_address
    monkeypatch.setattr(fc, "FISHAUDIO_API", f"http://{host}:{port}")
    monkeypatch.setattr(
        "distr.core.trial_proxy.resolve_fishaudio_endpoints",
        lambda key, default_http_url, default_ws_url: (f"http://{host}:{port}", default_ws_url, key),
    )
    fc.reset_fishaudio_transport()
    first = fc.get_http_client()
    audio_a = fc.synthesize_audio("sk-test", "Hello there.")
    audio_b = fc.synthesize_audio("sk-test", "Second line.")
    second = fc.get_http_client()
    assert first is second
    assert audio_a.startswith(b"RIFF")
    assert audio_b.startswith(b"RIFF")
    assert _SlowOrTimeoutHandler.hits == 2


def test_http_read_timeout_against_hung_server(monkeypatch, fake_http_server):
    host, port = fake_http_server.server_address
    _SlowOrTimeoutHandler.hang = True
    monkeypatch.setattr(
        "distr.core.trial_proxy.resolve_fishaudio_endpoints",
        lambda key, default_http_url, default_ws_url: (f"http://{host}:{port}", default_ws_url, key),
    )
    monkeypatch.setattr(fc, "_READ_TIMEOUT", 0.2)
    monkeypatch.setattr(fc, "_TTS_TIMEOUT", 0.2)
    fc.reset_fishaudio_transport()
    started = time.monotonic()
    with pytest.raises(Exception):
        fc.synthesize_audio("sk-test", "This should time out.")
    assert time.monotonic() - started < 3.0


def test_http_reconnects_after_stale_keepalive(monkeypatch):
    calls = {"n": 0}

    class _Resp:
        is_success = True
        status_code = 200
        content = b"RIFFDATA"
        text = ""

    class _Client:
        is_closed = False

        def __init__(self, timeout=None, **kwargs):
            pass

        def post(self, url, headers=None, json=None, timeout=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise fc.httpx.RemoteProtocolError("keepalive closed")
            return _Resp()

        def close(self):
            self.is_closed = True

    fc.reset_fishaudio_transport()
    monkeypatch.setattr(fc.httpx, "Client", _Client)
    audio = fc.synthesize_audio("sk-test", "Retry after stale keepalive.")
    assert audio == b"RIFFDATA"
    assert calls["n"] == 2


async def _serve_fish_ws(handler, host="127.0.0.1"):
    server = await websockets.serve(handler, host, 0)
    port = server.sockets[0].getsockname()[1]
    return server, port


def test_websocket_first_audio_budget_against_slow_server(monkeypatch):
    async def slow_handler(ws):
        await asyncio.sleep(1.0)
        await ws.send(msgpack.packb({"event": "audio", "audio": b"\x01\x00"}, use_bin_type=True))
        await ws.send(msgpack.packb({"event": "finish", "reason": "stop"}, use_bin_type=True))

    async def run():
        server, port = await _serve_fish_ws(slow_handler)
        try:
            monkeypatch.setattr(fc, "_FIRST_AUDIO_BUDGET", 0.15)
            monkeypatch.setattr(fc, "_LIVE_REPLY_FIRST_AUDIO_TIMEOUT", 0.15)
            monkeypatch.setattr(
                "distr.core.trial_proxy.resolve_fishaudio_endpoints",
                lambda key, default_http_url, default_ws_url: (
                    default_http_url,
                    f"ws://127.0.0.1:{port}",
                    key,
                ),
            )
            with pytest.raises((TimeoutError, asyncio.TimeoutError)):
                async for _ in fc.iter_pcm_audio("sk-test", "Hello slow server."):
                    pass
        finally:
            server.close()
            await server.wait_closed()
            await fc.drop_warm_pcm_socket()

    asyncio.run(run())


def test_websocket_reconnects_after_stale_keepalive(monkeypatch):
    state = {"connects": 0}

    async def handler(ws):
        state["connects"] += 1
        if state["connects"] == 1:
            await ws.close(1011, "keepalive ping timeout")
            return
        async for raw in ws:
            msg = msgpack.unpackb(raw, raw=False)
            if msg.get("event") == "stop":
                await ws.send(msgpack.packb({"event": "audio", "audio": b"\x02\x00\x03\x00"}, use_bin_type=True))
                await ws.send(msgpack.packb({"event": "finish", "reason": "stop"}, use_bin_type=True))
                return

    async def run():
        server, port = await _serve_fish_ws(handler)
        chunks = []
        try:
            monkeypatch.setattr(
                "distr.core.trial_proxy.resolve_fishaudio_endpoints",
                lambda key, default_http_url, default_ws_url: (
                    default_http_url,
                    f"ws://127.0.0.1:{port}",
                    key,
                ),
            )
            async for chunk in fc.iter_pcm_audio("sk-test", "Reconnect please."):
                chunks.append(chunk)
        finally:
            server.close()
            await server.wait_closed()
            await fc.drop_warm_pcm_socket()
        return chunks

    chunks = asyncio.run(run())
    assert chunks == [b"\x02\x00\x03\x00"]
    assert state["connects"] == 2


def test_warm_websocket_is_reused_for_the_next_utterance(monkeypatch):
    state = {"connects": 0}

    async def handler(ws):
        state["connects"] += 1
        async for raw in ws:
            msg = msgpack.unpackb(raw, raw=False)
            if msg.get("event") == "stop":
                await ws.send(msgpack.packb({"event": "audio", "audio": b"\x04\x00"}, use_bin_type=True))
                await ws.send(msgpack.packb({"event": "finish", "reason": "stop"}, use_bin_type=True))

    async def run():
        server, port = await _serve_fish_ws(handler)
        try:
            monkeypatch.setattr(
                "distr.core.trial_proxy.resolve_fishaudio_endpoints",
                lambda key, default_http_url, default_ws_url: (
                    default_http_url,
                    f"ws://127.0.0.1:{port}",
                    key,
                ),
            )
            first = [chunk async for chunk in fc.iter_pcm_audio("sk-test", "One.")]
            second = [chunk async for chunk in fc.iter_pcm_audio("sk-test", "Two.")]
            return first, second
        finally:
            server.close()
            await server.wait_closed()
            await fc.drop_warm_pcm_socket()

    first, second = asyncio.run(run())
    assert first == [b"\x04\x00"]
    assert second == [b"\x04\x00"]
    assert state["connects"] == 1


def test_fishaudio_service_falls_back_when_first_audio_exceeds_budget(monkeypatch):
    from distr.core.agent.libs import OutputAudioRawFrame
    from distr.core.agent.services.tts import fishaudio, fishaudio_client

    class _Fallback:
        async def run_tts(self, text):
            yield OutputAudioRawFrame(audio=b"\x11\x00" * 20, sample_rate=44100, num_channels=1)

    async def slow_stream(*args, **kwargs):
        await asyncio.sleep(0.3)
        yield b"\x00\x00"
        if False:
            yield b""

    async def run():
        monkeypatch.setattr(fishaudio_client, "iter_pcm_audio", slow_stream)
        monkeypatch.setattr(fishaudio_client, "_FIRST_AUDIO_BUDGET", 0.05)
        service = fishaudio.FishAudioTTSService(
            api_key="test",
            voice_id="voice",
            fallback_tts_service=_Fallback(),
        )
        service._wait_for_startup_audio = lambda: asyncio.sleep(0, result=True)
        frames = []
        async for frame in service.run_tts("Speak this fallback sentence."):
            frames.append(frame)
        return frames

    frames = asyncio.run(run())
    audio = b"".join(frame.audio for frame in frames if isinstance(frame, OutputAudioRawFrame))
    assert audio.startswith(b"\x11\x00")

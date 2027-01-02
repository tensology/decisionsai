"""Fish Audio TTS wiring: registry, request body, key validation."""

from distr.core.agent.services.tts.fishaudio_config import (
    DEFAULT_FISHAUDIO_TTS_MODEL,
    DEFAULT_FISHAUDIO_VOICE,
    resolve_fishaudio_tts_model,
)


def test_resolve_fishaudio_tts_model():
    assert resolve_fishaudio_tts_model(None) == DEFAULT_FISHAUDIO_TTS_MODEL
    assert resolve_fishaudio_tts_model("bogus") == DEFAULT_FISHAUDIO_TTS_MODEL
    assert resolve_fishaudio_tts_model("s2.1-pro") == "s2.1-pro"


def test_fishaudio_descriptor_registered():
    from distr.core.agent.services.tts.registry import tts_registry

    desc = tts_registry.get("fishaudio")
    assert desc.id == "fishaudio"
    assert desc.default_voice == DEFAULT_FISHAUDIO_VOICE
    assert desc.settings_key == "fishaudio_voice"
    assert desc.normalize_provider_name("Fish Audio (Online)") == "fishaudio"


def test_validate_fishaudio_registered():
    from distr.core import api_validation

    assert callable(api_validation.validate_fishaudio)


def test_synthesize_sends_model_header_and_reference_id(monkeypatch):
    from distr.core.agent.services.tts import fishaudio_client

    captured = {}

    class _Resp:
        is_success = True
        status_code = 200
        content = b"RIFF...."
        text = ""

    class _Client:
        def __init__(self, timeout=None, **kwargs):
            captured["timeout"] = timeout
            captured["limits"] = kwargs.get("limits")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None, timeout=None):
            captured["url"] = url
            captured["headers"] = headers
            captured["json"] = json
            captured["request_timeout"] = timeout
            return _Resp()

        def close(self):
            captured["closed"] = True

        @property
        def is_closed(self):
            return False

    fishaudio_client.reset_fishaudio_transport()
    monkeypatch.setattr(fishaudio_client.httpx, "Client", _Client)
    audio = fishaudio_client.synthesize_audio(
        "sk-test",
        "Hello",
        reference_id=DEFAULT_FISHAUDIO_VOICE,
        model="s2.1-pro-free",
        speed=1.1,
    )
    assert audio == b"RIFF...."
    assert captured["url"] == "https://api.fish.audio/v1/tts"
    assert captured["headers"]["model"] == "s2.1-pro-free"
    assert captured["headers"]["Authorization"] == "Bearer sk-test"
    assert captured["json"]["text"] == "Hello"
    assert captured["json"]["reference_id"] == DEFAULT_FISHAUDIO_VOICE
    assert captured["json"]["prosody"]["speed"] == 1.1
    assert captured["json"]["latency"] == "normal"
    timeout = captured["timeout"]
    assert getattr(timeout, "connect", None) == fishaudio_client._CONNECT_TIMEOUT
    assert captured["limits"] is not None


def test_iter_pcm_audio_streams_chunks(monkeypatch):
    import asyncio

    import msgpack

    from distr.core.agent.services.tts import fishaudio_client

    captured = {}
    chunks_out = []

    class _WS:
        def __init__(self):
            self.sent = []
            self._out = [
                msgpack.packb({"event": "audio", "audio": b"\x01\x00"}, use_bin_type=True),
                msgpack.packb({"event": "audio", "audio": b"\x02\x00\x03\x00"}, use_bin_type=True),
                msgpack.packb({"event": "finish", "reason": "stop"}, use_bin_type=True),
            ]

        async def send(self, data):
            self.sent.append(msgpack.unpackb(data, raw=False))

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self._out:
                raise StopAsyncIteration
            return self._out.pop(0)

    ws = _WS()

    class _CM:
        async def __aenter__(self):
            return ws

        async def __aexit__(self, *args):
            return False

    def _connect(url, **kwargs):
        captured["url"] = url
        captured["headers"] = kwargs.get("additional_headers")
        return _CM()

    monkeypatch.setattr(fishaudio_client.websockets, "connect", _connect)

    async def _collect():
        async for chunk in fishaudio_client.iter_pcm_audio(
            "sk-test",
            "Hello",
            reference_id=DEFAULT_FISHAUDIO_VOICE,
            model="s2.1-pro-free",
        ):
            chunks_out.append(chunk)

    asyncio.run(_collect())
    assert chunks_out == [b"\x01\x00", b"\x02\x00\x03\x00"]
    assert captured["url"] == "wss://api.fish.audio/v1/tts/live"
    assert captured["headers"]["model"] == "s2.1-pro-free"
    events = [m["event"] for m in ws.sent]
    assert events == ["start", "text", "flush", "stop"]
    assert ws.sent[0]["request"]["format"] == "pcm"
    assert ws.sent[0]["request"]["latency"] == "low"
    assert "chunk_length" not in ws.sent[0]["request"]
    assert ws.sent[1]["text"] == "Hello"


def test_list_voices_merges_owned_and_library(monkeypatch):
    from distr.core.agent.services.tts import fishaudio_client

    def fake_list(_key, params):
        if params.get("self") == "true":
            return [{"id": "mine-1", "name": "My Clone", "owned": True}]
        if params.get("licensed") == "true":
            return [
                {"id": "mine-1", "name": "dup", "owned": False},
                {"id": "lib-1", "name": "Licensed Voice", "owned": False, "languages": ["ja"]},
            ]
        if params.get("language") == "en":
            return [{"id": "en-1", "name": "Sarah", "owned": False, "languages": ["en"]}]
        return [{"id": "pop-1", "name": "Smash", "owned": False, "languages": ["en"]}]

    monkeypatch.setattr(fishaudio_client, "_list_models", fake_list)
    voices = fishaudio_client.list_voices("sk-test")
    ids = [v["id"] for v in voices]
    assert ids.count("mine-1") == 1
    owned = next(v for v in voices if v["id"] == "mine-1")
    assert owned["custom"] is True
    assert any(v["id"] == "lib-1" for v in voices)
    assert any(v["id"] == "en-1" and v["name"] == "Sarah" for v in voices)
    assert any("ja" in v["name"] for v in voices if v["id"] == "lib-1")
    default = next(v for v in voices if v["id"] == DEFAULT_FISHAUDIO_VOICE)
    assert default["name"] == "Fish Audio"


def test_thirdparty_js_lists_fishaudio():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    thirdparty_js = (root / "distr/gui/web/static/settings/js/thirdparty.js").read_text(
        encoding="utf-8"
    )
    general_html = (
        root / "distr/gui/web/templates/settings/sections/general.html"
    ).read_text(encoding="utf-8")
    assert "id: 'fishaudio'" in thirdparty_js
    assert "fishaudio_voice_options" in general_html
    assert "s2.1-pro-free" in general_html
    assert 'data-provider-id="' in thirdparty_js
    settings_html = (
        root / "distr/gui/web/templates/settings/settings.html"
    ).read_text(encoding="utf-8")
    # Assert the script is wired, not a cache-busting query that churns.
    assert "thirdparty.js" in settings_html
    assert "iconPath: '/assets/img/providers/fishaudio.png'" in thirdparty_js
    assert "iconPath: '/assets/img/providers/tensology.png'" in thirdparty_js
    assert "general.js" in settings_html
    chat_js = "\n".join(
        p.read_text(encoding="utf-8")
        for p in sorted((root / "distr/gui/web/static/chat/js").glob("chat*.js"))
    )
    assert "'fishaudio'" in chat_js
    assert "fishaudio-voices" in chat_js


def test_hot_swap_and_voice_settings_entry():
    from distr.core.agent.services.tts.fishaudio_descriptor import FishAudioDescriptor

    desc = FishAudioDescriptor()
    cfg = desc.get_hot_swap_config(
        "voice-1",
        {"fishaudio_key": "sk-live", "fishaudio_tts_model": "s2.1-pro"},
    )
    assert cfg["engine"] == "fishaudio"
    assert cfg["voice_id"] == "voice-1"
    assert cfg["api_key"] == "sk-live"
    assert cfg["model"] == "s2.1-pro"
    engine, key, default, extra = desc.get_voice_settings_entry()
    assert engine == "fishaudio"
    assert key == "fishaudio_voice"
    assert extra == {"api_key": "fishaudio_key"}
    assert default == DEFAULT_FISHAUDIO_VOICE


def test_fishaudio_display_name_uses_local_custom_voice(monkeypatch):
    from types import SimpleNamespace

    from distr.core.agent.services.tts.fishaudio_descriptor import FishAudioDescriptor

    class Query:
        def filter(self, *args):
            return self

        def first(self):
            return SimpleNamespace(name="Hayley Williams")

    class Session:
        def query(self, model):
            return Query()

        def close(self):
            pass

    monkeypatch.setattr("distr.core.db.get_session", lambda: Session())
    assert FishAudioDescriptor().resolve_display_name("fish-id", {}) == "Hayley Williams"


def test_online_provider_gate_and_tts_providers_api(monkeypatch):
    from pathlib import Path

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from distr.gui.web.routes.settings import create_routes
    from distr.gui.web.routes.settings import voices as voices_mod

    settings = {
        "fishaudio_enabled": True,
        "fishaudio_key": "sk-test",
        "openai_enabled": False,
        "openai_key": "",
        "elevenlabs_enabled": False,
        "elevenlabs_key": "",
        "pixazo_enabled": False,
        "pixazo_key": "",
    }
    monkeypatch.setattr(
        "distr.core.settings.load_settings_from_db",
        lambda: settings,
    )
    monkeypatch.setattr(
        "distr.core.agent.services.tts.fishaudio_descriptor.FishAudioDescriptor.get_voices",
        lambda self: [{"id": DEFAULT_FISHAUDIO_VOICE, "name": "Demo"}],
    )

    templates = Path(__file__).resolve().parents[2] / "distr/gui/web/templates"
    app = FastAPI()
    app.include_router(create_routes(templates), prefix="/api")
    client = TestClient(app)

    assert voices_mod._tts_online_provider_verified(settings, "fishaudio") is True
    gated = dict(settings)
    gated["fishaudio_enabled"] = False
    assert voices_mod._tts_online_provider_verified(gated, "fishaudio") is False

    resp = client.get("/api/tts/providers")
    assert resp.status_code == 200
    ids = [p["id"] for p in resp.json()]
    assert "fishaudio" in ids
    fish = next(p for p in resp.json() if p["id"] == "fishaudio")
    assert fish["settings_key"] == "fishaudio_voice"
    assert fish["voices"][0]["id"] == DEFAULT_FISHAUDIO_VOICE
    assert fish["supports_custom_voices"] is True


def test_validate_and_thirdparty_endpoints(monkeypatch):
    from pathlib import Path

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from distr.gui.web.routes.settings import create_routes

    monkeypatch.setattr(
        "distr.core.settings.load_settings_from_db",
        lambda: {
            "fishaudio_enabled": False,
            "fishaudio_key": "",
            "ollama_url": "http://localhost:11434/",
        },
    )
    monkeypatch.setattr(
        "distr.core.api_validation.validate_fishaudio",
        lambda key: (key == "sk-good", "" if key == "sk-good" else "Invalid API key"),
    )

    templates = Path(__file__).resolve().parents[2] / "distr/gui/web/templates"
    app = FastAPI()
    app.include_router(create_routes(templates), prefix="/api")
    client = TestClient(app)

    third = client.get("/api/thirdparty")
    assert third.status_code == 200
    body = third.json()
    assert "fishaudio_enabled" in body
    assert body["fishaudio_key_set"] is False

    bad = client.post("/api/validate", json={"provider": "fishaudio", "key": "nope"})
    assert bad.status_code == 200
    assert bad.json()["valid"] is False

    good = client.post("/api/validate", json={"provider": "fishaudio", "key": "sk-good"})
    assert good.status_code == 200
    assert good.json()["valid"] is True


def test_generate_audio_writes_wav(monkeypatch, tmp_path):
    from distr.core.agent.services.tts.fishaudio_descriptor import FishAudioDescriptor

    written = {}

    monkeypatch.setattr(
        "distr.core.settings.load_settings_from_db",
        lambda: {
            "fishaudio_key": "sk-test",
            "fishaudio_voice": DEFAULT_FISHAUDIO_VOICE,
            "fishaudio_tts_model": "s2.1-pro-free",
        },
    )
    monkeypatch.setattr(
        "distr.core.agent.services.tts.fishaudio_client.synthesize_audio",
        lambda *args, **kwargs: b"wav-bytes",
    )
    monkeypatch.setattr(
        "soundfile.read",
        lambda *_a, **_k: (__import__("numpy").zeros(16, dtype="float32"), 44100),
    )
    monkeypatch.setattr(
        "distr.core.audio.tts_handler._resample_audio",
        lambda audio, sample_rate, _target: (audio, sample_rate),
    )

    def fake_write(path, audio, rate):
        written["path"] = path
        written["rate"] = rate

    monkeypatch.setattr("soundfile.write", fake_write)
    out = tmp_path / "sample.wav"
    FishAudioDescriptor().generate_audio("Hello", DEFAULT_FISHAUDIO_VOICE, 1.0, str(out))
    assert written["path"] == str(out)
    assert written["rate"] == 44100


def test_live_fishaudio_tts_roundtrip():
    """Hit Fish Audio when FISH_AUDIO_API_KEY or FISH_API_KEY is set."""
    import os

    import pytest

    key = (os.environ.get("FISH_AUDIO_API_KEY") or os.environ.get("FISH_API_KEY") or "").strip()
    if not key:
        pytest.skip("Set FISH_AUDIO_API_KEY to run live Fish Audio TTS")

    from distr.core.agent.services.tts.fishaudio_client import list_voices, probe_api_key, synthesize_audio

    ok, err = probe_api_key(key)
    assert ok, err
    voices = list_voices(key)
    assert voices
    audio = synthesize_audio(
        key,
        "Decisions AI Fish Audio check.",
        reference_id=voices[0]["id"],
        model="s2.1-pro-free",
    )
    assert len(audio) > 100


def test_clone_voice_posts_studio_model(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from distr.core.agent.services.tts.fishaudio_descriptor import FishAudioDescriptor

    sample = tmp_path / "clip.wav"
    sample.write_bytes(b"RIFF")
    captured = {}

    monkeypatch.setattr(
        "distr.core.settings.load_settings_from_db",
        lambda: {"fishaudio_key": "sk-clone"},
    )

    def fake_create(api_key, title, audio_paths, **kwargs):
        captured["api_key"] = api_key
        captured["title"] = title
        captured["paths"] = list(audio_paths)
        captured["visibility"] = kwargs.get("visibility")
        return {"_id": "cloned-model-1"}

    monkeypatch.setattr(
        "distr.core.agent.services.tts.fishaudio_client.create_voice_model",
        fake_create,
    )
    voice = SimpleNamespace(
        name="Studio Clone",
        personality="calm",
        status="processing",
        error_message="",
        provider_voice_id="",
    )
    commits = []
    session = SimpleNamespace(commit=lambda: commits.append(True))
    FishAudioDescriptor().clone_voice(voice, [str(sample)], session)
    assert voice.status == "ready"
    assert voice.provider_voice_id == "cloned-model-1"
    assert captured["api_key"] == "sk-clone"
    assert captured["title"] == "Studio Clone"
    assert captured["visibility"] == "private"
    assert commits


def test_create_voice_model_sends_multipart(monkeypatch, tmp_path):
    from distr.core.agent.services.tts import fishaudio_client

    clip = tmp_path / "a.wav"
    clip.write_bytes(b"wav")
    captured = {}

    class FakeResp:
        is_success = True
        status_code = 200
        content = b'{"_id":"m1","state":"trained"}'

        def json(self):
            return {"_id": "m1", "state": "trained"}

    class FakeClient:
        def __init__(self, timeout=None, **kwargs):
            captured["timeout"] = timeout

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, data=None, files=None, timeout=None):
            captured["url"] = url
            captured["headers"] = headers
            captured["data"] = data
            captured["files"] = files
            return FakeResp()

        def close(self):
            pass

        @property
        def is_closed(self):
            return False

    fishaudio_client.reset_fishaudio_transport()
    monkeypatch.setattr(fishaudio_client.httpx, "Client", FakeClient)
    payload = fishaudio_client.create_voice_model("sk-test", "My Voice", [str(clip)])
    assert payload["_id"] == "m1"
    assert captured["url"].endswith("/model")
    assert captured["headers"]["Authorization"] == "Bearer sk-test"
    assert "Content-Type" not in captured["headers"]
    assert captured["data"]["type"] == "tts"
    assert captured["data"]["train_mode"] == "fast"
    assert captured["files"][0][0] == "voices"


def test_fishaudio_run_tts_yields_transport_audio_frames(monkeypatch):
    import asyncio

    from distr.core.agent.libs import AudioRawFrame, OutputAudioRawFrame, TTSStartedFrame
    from distr.core.agent.services.tts.fishaudio import FishAudioTTSService

    async def _pcm_chunks(*args, **kwargs):
        yield b"\x00\x10" * 2000
        yield b"\x00\x10" * 2410

    monkeypatch.setattr(
        "distr.core.agent.services.tts.fishaudio_client.iter_pcm_audio",
        _pcm_chunks,
    )
    service = FishAudioTTSService(api_key="sk-test", voice_id="voice-1", voice_name="Demo")

    async def collect():
        out = []
        async for frame in service.run_tts("Hello from the transport."):
            out.append(frame)
        return out

    frames = asyncio.run(collect())
    assert any(isinstance(f, TTSStartedFrame) for f in frames)
    audio_frames = [
        f for f in frames
        if isinstance(f, (OutputAudioRawFrame, AudioRawFrame)) and getattr(f, "audio", b"")
    ]
    assert audio_frames
    assert sum(len(f.audio) for f in audio_frames) > 100


def test_fishaudio_stream_failure_falls_back_to_buffered_audio(monkeypatch):
    import asyncio
    import numpy as np

    from distr.core.agent.libs import AudioRawFrame, ErrorFrame, OutputAudioRawFrame
    from distr.core.agent.services.tts.fishaudio import FishAudioTTSService

    async def broken_stream(*args, **kwargs):
        raise RuntimeError("stream unavailable")
        yield b""

    monkeypatch.setattr(
        "distr.core.agent.services.tts.fishaudio_client.iter_pcm_audio", broken_stream
    )
    service = FishAudioTTSService(api_key="sk-test", voice_id="voice-1", voice_name="Demo")
    monkeypatch.setattr(service, "_generate_audio", lambda text: (np.ones(4410, dtype=np.float32) * 0.1, 44100))

    async def collect():
        return [frame async for frame in service.run_tts("Fallback please")]

    frames = asyncio.run(collect())
    assert any(isinstance(frame, (OutputAudioRawFrame, AudioRawFrame)) for frame in frames)
    assert not any(isinstance(frame, ErrorFrame) for frame in frames)


def test_fishaudio_falls_back_to_one_complete_clip_when_live_synthesis_fails(monkeypatch):
    import asyncio
    import io
    import json
    import threading

    import httpx
    import numpy as np
    import soundfile

    from distr.core.agent.libs import (
        InterruptionFrame,
        LLMFullResponseEndFrame,
        LLMFullResponseStartFrame,
        OutputAudioRawFrame,
        TextFrame,
        TTSStartedFrame,
        TTSStoppedFrame,
    )
    from distr.core.agent.services.tts.fishaudio import FishAudioTTSService
    from distr.core.agent.services.tts import fishaudio_client

    async def exercise():
        requests = []
        frames = []
        pcm = b"\xff\x7f" * 882 + b"\x01\x80" * 441
        wav = io.BytesIO()
        samples = np.concatenate((np.ones(882), -np.ones(441)))
        soundfile.write(wav, samples, 44100, format="WAV", subtype="FLOAT")
        request_started = asyncio.Event()
        interrupted_stream_entered = asyncio.Event()
        interrupted_stream_closed = asyncio.Event()
        release_audio = threading.Event()
        loop = asyncio.get_running_loop()

        def respond(request):
            requests.append((request.url.path, json.loads(request.content)))
            loop.call_soon_threadsafe(request_started.set)
            assert release_audio.wait(timeout=5)
            return httpx.Response(200, content=wav.getvalue())

        async def broken_socket(key, reply, **kwargs):
            async for chunk in reply:
                if chunk.startswith("Do not speak"):
                    interrupted_stream_entered.set()
                    try:
                        await asyncio.Future()
                    finally:
                        interrupted_stream_closed.set()
                break
            yield b"\x00\x00" * 882
            raise RuntimeError("the stream cut out before completion")

        monkeypatch.setattr(fishaudio_client, "iter_pcm_audio", broken_socket)
        create_client = httpx.Client
        monkeypatch.setattr(
            httpx, "Client",
            lambda **kwargs: create_client(transport=httpx.MockTransport(respond), **kwargs),
        )
        service = FishAudioTTSService(api_key="test", voice_id=DEFAULT_FISHAUDIO_VOICE)

        async def capture(frame, direction):
            frames.append(frame)

        service.push_frame = capture
        await service.process_frame(LLMFullResponseStartFrame(), None)
        await service.process_frame(TextFrame("Do not speak this superseded sentence."), None)
        await asyncio.wait_for(interrupted_stream_entered.wait(), timeout=1)
        service.mark_bargein()
        await service.process_frame(InterruptionFrame(), None)
        await asyncio.wait_for(interrupted_stream_closed.wait(), timeout=1)
        await service.process_frame(LLMFullResponseStartFrame(), None)
        frames.clear()
        await service.process_frame(TextFrame("The first sentence is ready to speak."), None)
        await service.process_frame(TextFrame(" The last phrase has no punctuation"), None)
        await asyncio.sleep(0)
        assert requests == []
        end = asyncio.create_task(service.process_frame(LLMFullResponseEndFrame(), None))
        try:
            await asyncio.wait_for(request_started.wait(), timeout=2)
            assert not any(isinstance(frame, OutputAudioRawFrame) for frame in frames)
        finally:
            release_audio.set()
        await asyncio.wait_for(end, timeout=2)

        assert len(requests) == 1
        path, body = requests[0]
        assert path == "/v1/tts"
        assert body["format"] == "wav"
        assert body["latency"] == "balanced"
        assert body["text"] == "The first sentence is ready to speak. The last phrase has no punctuation"
        assert [type(frame) for frame in frames] == [
            TTSStartedFrame, OutputAudioRawFrame, OutputAudioRawFrame,
            TTSStoppedFrame, LLMFullResponseEndFrame,
        ]
        assert b"".join(frame.audio for frame in frames if isinstance(frame, OutputAudioRawFrame)) == pcm
        assert service._reply_task is None

    asyncio.run(exercise())


def test_fishaudio_starts_one_live_reply_early_and_holds_pcm_until_finish(monkeypatch):
    import asyncio

    import msgpack

    from distr.core.agent.libs import (
        LLMFullResponseEndFrame, LLMFullResponseStartFrame, OutputAudioRawFrame, TextFrame,
        TTSStartedFrame, TTSStoppedFrame,
    )
    from distr.core.agent.services.tts import fishaudio_client
    from distr.core.agent.services.tts.fishaudio import FishAudioTTSService

    async def exercise():
        sockets = []
        frames = []
        first_text = asyncio.Event()
        stop_sent = asyncio.Event()
        pcm = b"\x01\x00" * 1323

        class Socket:
            def __init__(self):
                self.sent = []
                self.responses = asyncio.Queue()

            async def __aenter__(self):
                sockets.append(self)
                return self

            async def __aexit__(self, *exc):
                pass

            async def send(self, packed):
                event = msgpack.unpackb(packed, raw=False)
                self.sent.append(event)
                if event["event"] == "text" and not first_text.is_set():
                    self.responses.put_nowait(msgpack.packb({"event": "audio", "audio": pcm[:907]}))
                    first_text.set()
                elif event["event"] == "stop":
                    stop_sent.set()

            def __aiter__(self):
                return self

            async def __anext__(self):
                return await self.responses.get()

        monkeypatch.setattr(fishaudio_client.websockets, "connect", lambda *args, **kwargs: Socket())
        service = FishAudioTTSService(api_key="test", voice_id=DEFAULT_FISHAUDIO_VOICE)

        async def capture(frame, direction):
            frames.append(frame)

        service.push_frame = capture
        await service.process_frame(LLMFullResponseStartFrame(), None)
        await service.process_frame(TextFrame("Here is the first sentence."), None)
        await asyncio.wait_for(first_text.wait(), timeout=1)
        assert [event["event"] for event in sockets[0].sent] == ["start", "text", "flush"]
        await service.process_frame(TextFrame(" The last phrase arrives later"), None)
        end = asyncio.create_task(service.process_frame(LLMFullResponseEndFrame(), None))
        await asyncio.wait_for(stop_sent.wait(), timeout=1)
        assert not any(isinstance(frame, OutputAudioRawFrame) for frame in frames)
        socket, = sockets
        assert [event["event"] for event in socket.sent] == ["start", "text", "flush", "text", "flush", "stop"]
        assert socket.sent[0]["request"]["latency"] == "low"
        assert "".join(event["text"] for event in socket.sent if event["event"] == "text").strip() == (
            "Here is the first sentence. The last phrase arrives later"
        )
        socket.responses.put_nowait(msgpack.packb({"event": "audio", "audio": pcm[907:]}))
        socket.responses.put_nowait(msgpack.packb({"event": "finish", "reason": "stop"}))
        await asyncio.wait_for(end, timeout=1)

        assert [type(frame) for frame in frames] == [
            LLMFullResponseStartFrame, TTSStartedFrame, OutputAudioRawFrame, OutputAudioRawFrame,
            TTSStoppedFrame, LLMFullResponseEndFrame,
        ]
        assert b"".join(frame.audio for frame in frames if isinstance(frame, OutputAudioRawFrame)) == pcm

    asyncio.run(exercise())


def test_fishaudio_starts_before_finish_without_underrunning_on_measured_free_tier_timing(monkeypatch):
    import asyncio

    from distr.core.agent.libs import OutputAudioRawFrame, TTSStartedFrame, TTSStoppedFrame
    from distr.core.agent.services.tts import fishaudio, fishaudio_client

    async def exercise():
        now = 0.0
        provider_finished = False
        # Cumulative PCM from a three-sentence live Fish Audio Free probe.
        arrivals = [
            (2.97, 0.46), (4.57, 0.93), (7.70, 1.49), (12.58, 2.97),
            (14.55, 4.23), (16.11, 5.14), (17.24, 5.61), (18.41, 5.98),
        ]
        reply = fishaudio._ReplyText()
        reply.append("The sun came out and we opened the windows.")
        reply.append("The birds sang by the garden gate.")
        reply.append("Then it was time to go home.")
        reply.finish()

        async def stream(*args, **kwargs):
            nonlocal now, provider_finished
            last_samples = 0
            for now, duration in arrivals:
                samples = round(duration * 44100)
                yield b"\x01\x00" * (samples - last_samples)
                last_samples = samples
            provider_finished = True

        monkeypatch.setattr(fishaudio, "monotonic", lambda: now, raising=False)
        monkeypatch.setattr(fishaudio_client, "iter_pcm_audio", stream)
        service = fishaudio.FishAudioTTSService(api_key="test", voice_id=DEFAULT_FISHAUDIO_VOICE)

        first_audio = None
        queued_until = 0.0
        audio = bytearray()
        lifecycle = []
        async for frame in service.run_tts(reply):
            if isinstance(frame, OutputAudioRawFrame):
                if first_audio is None:
                    assert not provider_finished
                    first_audio = now
                    queued_until = now
                else:
                    assert now <= queued_until + 0.001, "speaker would have run out of audio"
                audio.extend(frame.audio)
                queued_until += len(frame.audio) / 88200
            else:
                lifecycle.append(type(frame))

        assert 12.58 <= first_audio < 18.41
        assert audio == b"\x01\x00" * round(5.98 * 44100)
        assert lifecycle == [TTSStartedFrame, TTSStoppedFrame]

    asyncio.run(exercise())


def test_fishaudio_rebuffers_after_an_unexpected_stall_and_does_not_replay_on_failure(monkeypatch):
    import asyncio

    from distr.core.agent.libs import ErrorFrame, OutputAudioRawFrame, TTSStartedFrame, TTSStoppedFrame
    from distr.core.agent.services.tts import fishaudio, fishaudio_client

    async def exercise():
        now = 0.0
        fallback_calls = []
        reply = fishaudio._ReplyText()
        reply.append("We waited for the train and went home as soon as it arrived.")
        reply.finish()

        async def stream(*args, **kwargs):
            nonlocal now
            for now, duration, marker in [
                (0.25, 0.66, b"\x01\x00"),
                (1.10, 1.00, b"\x02\x00"),
                (3.00, 0.20, b"\x03\x00"),
                (3.40, 2.10, b"\x04\x00"),
            ]:
                yield marker * round(duration * 44100)
            raise RuntimeError("the provider disconnected after playback started")

        monkeypatch.setattr(fishaudio, "monotonic", lambda: now)
        monkeypatch.setattr(fishaudio_client, "iter_pcm_audio", stream)
        service = fishaudio.FishAudioTTSService(api_key="test", voice_id=DEFAULT_FISHAUDIO_VOICE)
        service._generate_audio = lambda text: fallback_calls.append(text)

        audio = bytearray()
        output_times = set()
        lifecycle = []
        async for frame in service.run_tts(reply):
            if isinstance(frame, OutputAudioRawFrame):
                audio.extend(frame.audio)
                output_times.add(now)
            else:
                lifecycle.append(type(frame))

        assert output_times == {1.10, 3.40}
        assert audio == (
            b"\x01\x00" * round(0.66 * 44100) + b"\x02\x00" * 44100
            + b"\x03\x00" * round(0.20 * 44100) + b"\x04\x00" * round(2.10 * 44100)
        )
        assert lifecycle == [TTSStartedFrame, ErrorFrame, TTSStoppedFrame]
        assert fallback_calls == []

    asyncio.run(exercise())


def test_fishaudio_can_play_before_the_text_ends_when_fish_is_ahead_of_the_speaker():
    from distr.core.agent.services.tts.fishaudio import _ReplyPlaybackBuffer

    playback = _ReplyPlaybackBuffer()
    bytes_per_second = 88200
    playback.receive(bytes_per_second, 0.0)
    assert not playback.can_release(bytes_per_second, None, 0.0)

    playback.receive(bytes_per_second, 0.8)
    assert playback.can_release(2 * bytes_per_second, None, 0.8)

    slow = _ReplyPlaybackBuffer()
    slow.receive(bytes_per_second // 2, 0.0)
    slow.receive(bytes_per_second, 2.0)
    assert not slow.can_release(3 * bytes_per_second // 2, None, 2.0)


def test_fishaudio_can_start_within_three_seconds_on_the_measured_fast_reply():
    from distr.core.agent.services.tts.fishaudio import _ReplyPlaybackBuffer

    playback = _ReplyPlaybackBuffer()
    buffered = 0
    starts = []
    # Packet timing from replaying the same 197-character reply against Fish.
    for now, duration in [
        (1.851, .464), (1.872, .093), (2.091, .464),
        (2.116, .464), (2.333, .557), (3.144, 1.300),
    ]:
        size = round(duration * 44100) * 2
        playback.receive(size, now)
        buffered += size
        if playback.can_release(buffered, 12.7, now):
            if playback.queued_until is None:
                starts.append(now)
            else:
                assert now < playback.queued_until
            playback.release(buffered, now)
            buffered = 0

    assert starts == [2.333]


def test_fishaudio_connects_at_speech_end_and_reuses_the_socket_for_the_reply(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from distr.core.agent.libs import (
        LLMFullResponseEndFrame, LLMFullResponseStartFrame, OutputAudioRawFrame,
        TextFrame, UserStoppedSpeakingFrame,
    )
    from distr.core.agent.services.tts import fishaudio, fishaudio_client

    async def exercise():
        connected = asyncio.Event()
        closed = asyncio.Event()
        ws = SimpleNamespace(close_code=None)

        async def close():
            closed.set()

        ws.close = close
        received = []

        async def open_socket(key, model):
            connected.set()
            return ws

        async def speech(key, text, **kwargs):
            assert kwargs["connection"] is ws
            async for chunk in text:
                received.append(chunk.strip())
            yield b"\x01\x00" * 882
            await ws.close()

        audio = []

        async def capture(frame, direction):
            if isinstance(frame, OutputAudioRawFrame):
                audio.append(frame.audio)

        monkeypatch.setattr(fishaudio_client, "open_live_reply_socket", open_socket)
        monkeypatch.setattr(fishaudio_client, "iter_pcm_audio", speech)
        service = fishaudio.FishAudioTTSService(api_key="test", voice_id=DEFAULT_FISHAUDIO_VOICE)
        service.push_frame = capture
        await service.process_frame(UserStoppedSpeakingFrame(), None)
        await asyncio.wait_for(connected.wait(), timeout=1)
        assert received == audio == []
        await service.process_frame(LLMFullResponseStartFrame(), None)
        await service.process_frame(TextFrame("Here is the opening sentence."), None)
        await service.process_frame(LLMFullResponseEndFrame(), None)
        assert received == ["Here is the opening sentence."]
        assert len(audio) == 1 and closed.is_set()
        assert service._prepared_socket is None

        closed.clear()
        connected.clear()
        await service.process_frame(UserStoppedSpeakingFrame(), None)
        await asyncio.wait_for(connected.wait(), timeout=1)
        await service.cleanup()
        assert closed.is_set()

    asyncio.run(exercise())

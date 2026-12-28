"""Regression tests for remote dictation idle-reload and remote TTS P2P ordering."""

from __future__ import annotations

import threading
import types
from pathlib import Path

import numpy as np
import soundfile as sf

from distr.core.agent.services.stt.whisper import WhisperSTTService
from distr.core.integrations.telegram.remote_tts_delivery import _deliver_live_pcm


def test_whisper_transcribe_file_reloads_after_idle_unload(tmp_path: Path):
    """transcribe_file must lazily reload Whisper when self.model was unloaded on idle."""
    wav_path = tmp_path / "remote_dictation.wav"
    samples = np.zeros(16000, dtype=np.float32)
    sf.write(str(wav_path), samples, 16000)

    svc = object.__new__(WhisperSTTService)
    svc.model_path = "base.en"
    svc.model = None
    svc._model_transcribe_lock = threading.RLock()
    svc._reaper_key = None

    reloaded = {"count": 0}

    class FakeSeg:
        def __init__(self, text: str):
            self.text = text

    class FakeModel:
        def transcribe(self, data, **_kwargs):
            assert isinstance(data, np.ndarray)
            return [FakeSeg("Hello remote dictation.")]

    def fake_ensure_loaded():
        reloaded["count"] += 1
        svc.model = FakeModel()

    svc._ensure_model_loaded = fake_ensure_loaded

    result = svc.transcribe_file(str(wav_path))
    assert reloaded["count"] == 1
    assert result == "Hello remote dictation."


def test_deliver_live_pcm_orders_start_chunks_end_on_same_p2p_channel():
    """When WebRTC P2P DataChannel is open, audio_start/end must stay FIFO with AUDP chunks."""
    events: list[tuple[str, object]] = []

    class FakePeer:
        def is_events_open(self) -> bool:
            return True

        def send_event(self, payload: dict) -> bool:
            events.append(("p2p_event", payload.get("type")))
            return True

        def send_binary(self, data: bytes) -> bool:
            events.append(("p2p_binary", data[:4]))
            return True

    class FakeManager:
        _webrtc_data_peer_instance = FakePeer()

        def _send_websocket_message(self, payload: dict) -> bool:
            events.append(("ws", payload.get("type")))
            return True

    fake_stream = types.SimpleNamespace(
        provider="fishaudio",
        mode="native",
        sample_rate=24000,
        chunks=iter([b"\x01\x02" * 6000, b"\x03\x04" * 6000]),
        close=lambda: None,
    )

    ok = _deliver_live_pcm(
        FakeManager(),
        request_id="req-42",
        spoken="Got it. Here is the full answer.",
        open_pcm_stream=lambda _text: fake_stream,
        is_cancelled=lambda: False,
        send_text_first=True,
        response_data=lambda **kw: kw,
    )

    assert ok is True
    assert events[0] == ("p2p_event", "remote_agent_audio_start")
    assert events[-1] == ("p2p_event", "remote_agent_audio_end")
    middle = events[1:-1]
    assert len(middle) >= 2
    assert all(item == ("p2p_binary", b"AUDP") for item in middle)
    # Nothing leaked onto the slower WebSocket relay out of order
    assert not any(kind == "ws" for kind, _ in events)

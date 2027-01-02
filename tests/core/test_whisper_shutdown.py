"""Whisper context must be freed once, after in-flight work, never double-freed."""

from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

from distr.core.agent.services.stt.whisper import WhisperSTTService


class _FakeWhisperModel:
    def __init__(self):
        self.close_calls = 0
        self.transcribe_calls = 0
        self.entered = threading.Event()
        self.release = threading.Event()
        self.block = False

    def transcribe(self, _audio_np, **_kwargs):
        self.transcribe_calls += 1
        if self.block:
            self.entered.set()
            self.release.wait(timeout=2.0)
        return [SimpleNamespace(text="ok")]

    def close(self):
        self.close_calls += 1
        if self.close_calls > 1:
            raise AssertionError("whisper context double-freed")


def _service_with_model(model):
    service = object.__new__(WhisperSTTService)
    service.model = model
    service.model_path = "base.en"
    service._stt_cancelled = False
    service._min_audio_duration_ms = 1000
    service._is_hands_free = False
    service._audio_artifacts = set()
    service._filler_words = set()
    service._model_transcribe_lock = threading.RLock()
    service._transcribe_lock = asyncio.Lock()
    service._owner_thread_id = threading.get_ident()
    service._native_free_count = 0
    service._whisper_shutdown = False
    service._warmup_thread = None
    service._streaming_ptt = None
    service._streaming_ptt_capture = None
    service._reaper_key = None
    return service


def test_whisper_shutdown_twice_frees_native_context_once():
    model = _FakeWhisperModel()
    service = _service_with_model(model)
    service.cleanup()
    service.cleanup()
    assert model.close_calls == 1
    assert service.model is None
    assert service._native_free_count == 1
    service.__del__()
    assert model.close_calls == 1


def test_whisper_shutdown_mid_transcription_waits_then_frees_once():
    model = _FakeWhisperModel()
    model.block = True
    service = _service_with_model(model)
    audio = b"\x01\x00" * 16000

    async def transcribe():
        frames = []
        async for frame in service.run_stt(audio):
            frames.append(frame)
        return frames

    worker_error = []

    def run_transcribe():
        try:
            asyncio.run(transcribe())
        except Exception as exc:
            worker_error.append(exc)

    thread = threading.Thread(target=run_transcribe, name="whisper-transcribe")
    thread.start()
    assert model.entered.wait(timeout=2.0)
    cleanup_done = threading.Event()

    def run_cleanup():
        service.cleanup()
        cleanup_done.set()

    cleaner = threading.Thread(target=run_cleanup, name="whisper-cleanup")
    cleaner.start()
    time.sleep(0.05)
    assert model.close_calls == 0
    model.release.set()
    thread.join(timeout=2.0)
    cleaner.join(timeout=2.0)
    assert cleanup_done.is_set()
    assert worker_error == []
    service.cleanup()
    assert model.close_calls == 1

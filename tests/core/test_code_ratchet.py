"""Tests for Wave 1 DRY TTS/STT consolidation and the one-way Complexity Ratchet."""

from __future__ import annotations

import json
from pathlib import Path

from distr.core.agent.services.stt.base import BaseSTTService
from distr.core.agent.services.tts.cloud_tts_base import CloudTTSService
from distr.core.agent.services.tts.coqui import CoquiTTSService
from distr.core.agent.services.tts.elevenlabs import ElevenLabsTTSService
from distr.core.agent.services.tts.fishaudio import FishAudioTTSService
from distr.core.agent.services.tts.kokoro import KokoroTTSService
from distr.core.agent.services.tts.supertonic import SupertonicTTSService
from distr.core.agent.services.tts.tts_pipeline_mixin import TTSPipelineMixin
from scripts import code_ratchet


def test_all_tts_providers_inherit_shared_controls_from_mixin() -> None:
    providers = (
        CloudTTSService,
        CoquiTTSService,
        ElevenLabsTTSService,
        FishAudioTTSService,
        KokoroTTSService,
        SupertonicTTSService,
    )
    shared = (
        "set_playback_speed",
        "set_speech_volume",
        "set_hands_free",
        "set_ptt_active",
        "_extract_complete_sentences",
        "_is_duplicate_sentence",
        "_mark_sentence_processed",
        "_emit_tts_started_event",
        "_build_pcm_audio_frame",
    )
    for cls in providers:
        for method_name in shared:
            assert getattr(cls, method_name) is getattr(TTSPipelineMixin, method_name), (
                f"{cls.__name__}.{method_name} should be inherited from TTSPipelineMixin"
            )


def test_base_stt_collect_and_pad_ptt_audio_and_prewarm() -> None:
    class _DummySTT(BaseSTTService):
        async def run_stt(self, audio: bytes):
            if False:
                yield audio

    stt = object.__new__(_DummySTT)
    stt._is_dictating = False
    prewarmed = []

    class _FakeTTS:
        def prepare_reply_connection(self):
            prewarmed.append(True)

    stt._tts_service = _FakeTTS()
    stt._prewarm_tts_on_ptt_release()
    assert prewarmed == [True]

    # 500ms of 16kHz 16-bit mono PCM = 16000 bytes -> padded to 1000ms (32000 bytes)
    stt._ptt_buffer_accumulator = [b"\x01\x00" * 4000, b"\x02\x00" * 4000]
    padded, orig_ms = stt._collect_and_pad_ptt_audio(min_duration_ms=1000, sample_rate=16000)
    assert orig_ms == 500.0
    assert len(padded) == 32000
    assert stt._ptt_buffer_accumulator == []


def test_code_ratchet_detects_growth_and_new_oversized_files(tmp_path: Path) -> None:
    counts = {
        "distr/core/a.py": 1800,
        "distr/core/small.py": 200,
    }
    baseline = code_ratchet.build_baseline(counts, max_new_file_lines=600)
    assert code_ratchet.evaluate_ratchet(counts, baseline)["ok"] is True

    # Shrinking a mammoth passes and records a win
    shrunk = dict(counts, **{"distr/core/a.py": 1750})
    res_shrunk = code_ratchet.evaluate_ratchet(shrunk, baseline)
    assert res_shrunk["ok"] is True
    assert res_shrunk["top_shrink_wins"][0]["lines_saved"] == 50

    # Growing a mammoth or adding a >600-line new file fails
    grown = dict(counts, **{"distr/core/a.py": 1805, "distr/core/new_big.py": 650})
    res_grown = code_ratchet.evaluate_ratchet(grown, baseline)
    assert res_grown["ok"] is False
    kinds = {r["kind"] for r in res_grown["regressions"]}
    assert kinds == {"exceeded_ceiling", "new_file_over_limit"}

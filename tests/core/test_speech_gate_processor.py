"""Capture-aware LLM->TTS speech gate (streaming response cueing)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from distr.core.agent.speech_gate_processor import SpeechCueBuffer


def test_response_started_during_capture_is_held_and_replayed_after_release():
    buf = SpeechCueBuffer()
    buf.begin_capture()
    assert buf.feed("start", "S", capture_active=True) == []
    assert buf.feed("text", "A", capture_active=True) == []
    assert buf.feed("text", "B", capture_active=True) == []
    assert buf.feed("end", "E", capture_active=True) == []
    assert buf.flush_ready() == []
    buf.end_capture()
    assert buf.flush_ready() == ["S", "A", "B", "E"]


def test_response_already_streaming_is_parked_whole_and_replayed():
    buf = SpeechCueBuffer()
    assert buf.feed("start", "S", capture_active=False) == ["S"]
    assert buf.feed("text", "A", capture_active=False) == ["A"]
    buf.begin_capture(tts_busy=False)  # in_response true -> park existing frames
    assert buf.parked is True and buf.held == ["S", "A"]
    assert buf.feed("text", "B", capture_active=True) == []
    assert buf.feed("end", "E", capture_active=True) == []
    buf.end_capture()
    assert buf.flush_ready() == ["S", "A", "B", "E"]
    assert buf.parked is False


def test_completed_response_not_busy_is_not_replayed_by_later_capture():
    buf = SpeechCueBuffer()
    buf.feed("start", "S", capture_active=False)
    buf.feed("text", "A", capture_active=False)
    buf.feed("end", "E", capture_active=False)
    buf.begin_capture(tts_busy=False)
    buf.end_capture()
    assert buf.flush_ready() == []
    # A new response arriving during capture is still held.
    assert buf.feed("start", "S2", capture_active=True) == []
    assert buf.feed("text", "A2", capture_active=True) == []
    buf.end_capture()
    assert buf.flush_ready() == ["S2", "A2"]


def test_capture_started_while_tts_busy_parks_completed_response_for_replay():
    buf = SpeechCueBuffer()
    buf.feed("start", "S", capture_active=False)
    buf.feed("text", "A", capture_active=False)
    buf.feed("end", "E", capture_active=False)
    buf.begin_capture(tts_busy=True)
    assert buf.parked is True
    buf.end_capture()
    assert buf.flush_ready() == ["S", "A", "E"]


def test_explicit_cancel_discards_parked_response():
    buf = SpeechCueBuffer()
    buf.begin_capture()
    buf.feed("start", "S", capture_active=True)
    buf.feed("text", "A", capture_active=True)
    buf.cancel()
    assert buf.flush_ready() == []
    assert buf.feed("text", "later", capture_active=False) == ["later"]


def test_multiple_captured_responses_flush_in_order():
    buf = SpeechCueBuffer()
    buf.begin_capture()
    buf.feed("start", "S1", capture_active=True)
    buf.feed("text", "A1", capture_active=True)
    buf.feed("end", "E1", capture_active=True)
    buf.feed("start", "S2", capture_active=True)
    buf.feed("text", "A2", capture_active=True)
    buf.feed("end", "E2", capture_active=True)
    buf.end_capture()
    assert buf.flush_ready() == ["S1", "A1", "E1", "S2", "A2", "E2"]


def test_pipeline_and_command_handler_wire_capture_gate():
    pipeline_src = Path("distr/core/agent/session_pipeline_mixin.py").read_text(encoding="utf-8")
    handlers_src = Path("distr/core/agent/command_handler.py").read_text(encoding="utf-8")
    assert "TurnSpeechGateProcessor(self)" in pipeline_src
    assert "processors.append(self.speech_gate_processor)" in pipeline_src
    for marker in ("gate.on_capture_started(park=for_dictation)", "gate.on_capture_ended()", "gate.on_cancel()"):
        assert marker in handlers_src, marker

import asyncio

import pytest

from distr.core.agent.services.llm.core_mixin import LLMSharedMixin


class _FakeTranscriptionFrame:
    def __init__(self, text: str):
        self.text = text


class _FakeErrorFrame:
    def __init__(self, error: str):
        self.error = error


class _EventQueue:
    def __init__(self):
        self.items = []

    def put(self, item, block=False):
        self.items.append(item)


class _ChatManager:
    def get_current_chat(self):
        return 123

    def add_user_message(self, chat_id, text, source_platform=None):
        # The agent now owns work-vs-conversation routing, so a dictation/PTT
        # transcript reaches _ensure_user_message_persisted instead of being
        # swallowed by the old pre-LLM WorkIntake router.
        return 1


class _Harness(LLMSharedMixin):
    def __init__(self):
        self._is_dictating = True
        self._dictation_one_shot = False
        self._one_shot_dictation_armed = False
        self._dictation_release_pending = False
        self._is_hands_free = False
        self._is_listening = True
        self._messages = []
        self._tools = []
        self._tools_dict = {}
        self._cancelled = False
        self._tts_service = None
        self.event_queue = _EventQueue()
        self.chat_manager = _ChatManager()
        self.typed = []
        self.pushed = []
        self.work_intakes = []
        self.generated = []

    async def _type_dictation_text(self, text: str):
        self.typed.append(text)

    async def push_frame(self, frame, direction):
        self.pushed.append((frame, direction))

    def _try_route_work_intake(self, text: str, *, source: str = "web") -> bool:
        self.work_intakes.append((text, source))
        return True

    async def _generate_response(self):
        # The agent now owns work-vs-conversation routing, so a transcript reaches
        # generation instead of the removed pre-LLM WorkIntake router.
        self.generated.append(
            self._messages[-1].get("content") if self._messages else ""
        )


def test_dictation_transcript_does_not_touch_agent_ptt_state(monkeypatch):
    import distr.core.agent.libs as libs

    monkeypatch.setattr(libs, "TranscriptionFrame", _FakeTranscriptionFrame)

    harness = _Harness()
    asyncio.run(harness.process_frame(_FakeTranscriptionFrame("ordinary dictated text"), None))

    assert harness.typed == ["ordinary dictated text"]
    assert not hasattr(harness, "_last_ptt_transcription_text")
    assert ("transcription_progress", {
        "chat_id": 123,
        "status_text": "",
        "done": False,
        "clear_live_preview": False,
        "discard_live_preview": True,
    }) in harness.event_queue.items


def test_released_hold_dictation_transcript_still_routes_to_typing(monkeypatch):
    import distr.core.agent.libs as libs

    monkeypatch.setattr(libs, "TranscriptionFrame", _FakeTranscriptionFrame)

    harness = _Harness()
    harness._is_dictating = False
    harness._dictation_release_pending = True

    asyncio.run(harness.process_frame(_FakeTranscriptionFrame("late flushed dictation"), None))

    assert harness.typed == ["late flushed dictation"]
    assert harness._dictation_release_pending is False
    assert not hasattr(harness, "_last_ptt_transcription_text")


@pytest.mark.parametrize("failed_capture", [
    _FakeTranscriptionFrame(""),
    _FakeErrorFrame("transcription failed"),
])
def test_failed_dictation_flush_does_not_type_next_agent_capture(monkeypatch, failed_capture):
    import distr.core.agent.libs as libs

    monkeypatch.setattr(libs, "TranscriptionFrame", _FakeTranscriptionFrame)
    monkeypatch.setattr(libs, "ErrorFrame", _FakeErrorFrame)

    harness = _Harness()
    harness._hands_free_before_dictation = False
    harness._finish_dictation_after_pending_transcript()

    async def capture():
        harness.set_ptt_active(True)
        await harness.process_frame(failed_capture, None)
        harness.set_ptt_active(False, expect_transcript=True)
        await harness.process_frame(_FakeTranscriptionFrame("agent request"), None)

    asyncio.run(capture())

    assert harness.typed == []
    assert harness.generated == ["agent request"]
    assert harness.work_intakes == []
    assert harness._dictation_release_pending is False
    assert harness._is_dictating is False
    assert harness._voice_capture_pending is False


@pytest.mark.parametrize("listening", [True, False])
@pytest.mark.parametrize(
    "terminal_frame, typed",
    [
        (_FakeTranscriptionFrame("dictated text"), ["dictated text"]),
        (_FakeTranscriptionFrame(""), []),
        (_FakeErrorFrame("transcription failed"), []),
    ],
)
def test_dictation_restores_continuous_mode_after_transcript(monkeypatch, listening, terminal_frame, typed):
    import distr.core.agent.libs as libs

    monkeypatch.setattr(libs, "TranscriptionFrame", _FakeTranscriptionFrame)
    monkeypatch.setattr(libs, "ErrorFrame", _FakeErrorFrame)

    harness = _Harness()
    harness._is_dictating = False
    harness._is_hands_free = True
    harness._start_dictation(worker_controls_audio=True)
    assert not harness._is_hands_free
    harness._finish_dictation_after_pending_transcript()
    harness.set_listening(listening)
    assert not harness._is_hands_free

    asyncio.run(harness.process_frame(terminal_frame, None))

    assert harness.typed == typed
    assert harness._is_hands_free
    assert harness._is_listening is listening
    assert [
        data for event, data in harness.event_queue.items if event == "hands_free_mode_changed"
    ] == [{"enabled": False, "dictation": True}, {"enabled": True, "dictation": True}]


def test_transcript_without_active_voice_capture_is_rejected(monkeypatch):
    import distr.core.agent.libs as libs

    monkeypatch.setattr(libs, "TranscriptionFrame", _FakeTranscriptionFrame)

    harness = _Harness()
    harness._is_dictating = False
    harness._voice_capture_pending = False
    harness._ptt_active = False

    asyncio.run(harness.process_frame(_FakeTranscriptionFrame("ambient speech"), None))

    assert harness.typed == []
    assert not hasattr(harness, "_last_ptt_transcription_text")
    assert harness.event_queue.items == []


def test_completed_ptt_reserves_exactly_one_transcript(monkeypatch):
    import distr.core.agent.libs as libs

    monkeypatch.setattr(libs, "TranscriptionFrame", _FakeTranscriptionFrame)

    harness = _Harness()
    harness._is_dictating = False
    harness._voice_capture_pending = True
    harness._ptt_active = False
    harness._messages = [{"role": "user", "content": "captured speech"}]

    asyncio.run(harness.process_frame(_FakeTranscriptionFrame("captured speech"), None))

    assert harness._voice_capture_pending is False
    assert harness._last_ptt_transcription_text == "captured speech"
    assert harness.work_intakes == []
    assert harness.generated == ["captured speech"]


def test_empty_completed_ptt_reports_no_speech_and_clears_authorization(monkeypatch):
    import distr.core.agent.libs as libs

    monkeypatch.setattr(libs, "TranscriptionFrame", _FakeTranscriptionFrame)

    harness = _Harness()
    harness._is_dictating = False
    harness._voice_capture_pending = True
    harness._ptt_active = False

    asyncio.run(harness.process_frame(_FakeTranscriptionFrame(""), None))

    assert harness._voice_capture_pending is False
    assert ("transcription_progress", {
        "chat_id": 123,
        "status_text": "I couldn't hear that. Please try again.",
        "done": True,
        "clear_live_preview": False,
        "discard_live_preview": False,
    }) in harness.event_queue.items


def test_context_dictation_feeds_chat_and_still_types(monkeypatch):
    import distr.core.agent.libs as libs

    monkeypatch.setattr(libs, "TranscriptionFrame", _FakeTranscriptionFrame)

    harness = _Harness()
    harness._dictation_output_mode = "context"
    recorded = []

    def _record(chat_id, note):
        recorded.append((chat_id, note))
        return {"id": "tool-1", "tool_name": "context_note", "chat_id": chat_id, "title": "Context"}

    monkeypatch.setattr(
        "distr.core.agent.tool_audit.record_context_note",
        _record,
    )

    asyncio.run(harness.process_frame(
        _FakeTranscriptionFrame("looking at the invoice, the tax is doubled"),
        None,
    ))

    assert harness.typed == ["looking at the invoice, the tax is doubled"]
    assert harness.pushed == []
    assert recorded == [(123, "looking at the invoice, the tax is doubled")]
    assert harness._injected_context_notes == ["looking at the invoice, the tax is doubled"]
    assert harness._messages == []
    assert harness._is_dictating is True
    assert harness.event_queue.items[-1][0] == "tool_executed"
    assert harness.event_queue.items[-1][1]["tool_name"] == "context_note"


def test_context_dictation_question_is_not_answered(monkeypatch):
    import distr.core.agent.libs as libs

    monkeypatch.setattr(libs, "TranscriptionFrame", _FakeTranscriptionFrame)

    harness = _Harness()
    harness._dictation_output_mode = "context"
    recorded = []
    monkeypatch.setattr(
        "distr.core.agent.tool_audit.record_context_note",
        lambda chat_id, note: recorded.append(note) or {"id": "tool-2", "chat_id": chat_id},
    )

    async def _generate():
        harness.generated = True

    harness._generate_response = _generate
    harness.generated = False

    asyncio.run(harness.process_frame(_FakeTranscriptionFrame("what is the tax?"), None))

    assert harness.typed == ["what is the tax?"]
    assert harness.pushed == []
    assert harness.generated is False
    assert harness._is_dictating is True
    assert recorded == ["what is the tax?"]


def test_stt_error_completed_ptt_reports_failure_and_clears_authorization(monkeypatch):
    import distr.core.agent.libs as libs

    monkeypatch.setattr(libs, "ErrorFrame", _FakeErrorFrame)

    harness = _Harness()
    harness._is_dictating = False
    harness._voice_capture_pending = True
    harness._ptt_active = False
    frame = _FakeErrorFrame("transcription failed")

    asyncio.run(harness.process_frame(frame, None))

    assert harness._voice_capture_pending is False
    assert ("transcription_progress", {
        "chat_id": 123,
        "status_text": "I couldn't transcribe that. Please try again.",
        "done": True,
        "clear_live_preview": False,
        "discard_live_preview": False,
    }) in harness.event_queue.items
    assert harness.pushed == [(frame, None)]

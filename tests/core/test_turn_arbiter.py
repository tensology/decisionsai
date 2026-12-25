"""Turn Arbiter: cueing, barge-in/park/resume, serialisation and aggregation."""

from __future__ import annotations

from types import SimpleNamespace
from queue import Queue
from unittest.mock import Mock

from distr.core.turn_runtime.arbiter import TurnArbiter


def _arbiter(*, quiet_gap=2.5, response_gap=0.2):
    now = [100.0]
    delivered = []
    events = []
    interrupted = []

    def deliver(payload):
        delivered.append(payload)

    arb = TurnArbiter(
        clock=lambda: now[0],
        quiet_gap=quiet_gap,
        response_gap=response_gap,
        schedule=lambda delay, callback: None,
        deliver=deliver,
        interrupt=lambda turn_id: interrupted.append(turn_id),
        telemetry=lambda event, **fields: events.append({"event": event, **fields}),
    )
    return arb, now, delivered, events, interrupted


def test_response_ready_during_dictation_is_cued_until_release_and_processing_finish():
    arb, now, delivered, events, _ = _arbiter()
    arb.on_capture("dictation", True)
    arb.submit_speech(
        "The report is fixed.", surface="voice", altitude="outcome", depth="surface",
        response_policy="ack_then_final",
    )
    assert delivered == []
    assert any(e["event"] == "turn_speech_cued" for e in events)

    arb.on_capture("dictation", False)
    arb.on_capture("dictation_processing", True)
    now[0] += 5.0
    assert arb.flush() is False and delivered == []

    arb.on_capture("dictation_processing", False)
    now[0] += 2.49
    assert arb.flush() is False and delivered == []
    now[0] += 0.02
    assert arb.flush() is True
    assert len(delivered) == 1 and delivered[0]["text"] == "The report is fixed."
    assert any(e["event"] == "turn_speech_started" for e in events)


def test_speaking_response_is_cut_by_dictation_parked_and_resumed_after_release():
    arb, now, delivered, events, interrupted = _arbiter()
    arb.submit_speech("Long spoken response.")
    assert len(delivered) == 1
    turn_id = delivered[0]["turn_id"]
    assert interrupted == []

    arb.on_capture("dictation", True)
    assert interrupted == [turn_id]
    assert any(e["event"] == "turn_speech_interrupted" for e in events)
    assert len(delivered) == 1 and delivered[0]["text"] == "Long spoken response."
    assert delivered[0]["turn_id"] == turn_id and delivered[0]["utterance_id"] == "utt-1"

    arb.on_capture("dictation", False)
    now[0] += 2.5
    assert arb.flush() is True
    assert len(delivered) == 2
    assert delivered[1]["turn_id"] == turn_id
    arb.on_speech_finished()
    assert arb.turns[turn_id]["state"] == "done"


def test_continue_plus_dictation_holds_work_response_then_plays_it():
    arb, now, delivered, events, _ = _arbiter()
    # "continue" starts work; while its response is ready, a quick dictation happens.
    arb.on_capture("dictation", True)
    arb.submit_speech("Continued: the deployment finished.", surface="voice", response_policy="ack_then_final")
    arb.on_capture("dictation", False)
    arb.on_capture("dictation_processing", True)
    now[0] += 1.0
    arb.on_capture("dictation_processing", False)
    now[0] += 2.5
    assert arb.flush() is True
    assert [d["text"] for d in delivered] == ["Continued: the deployment finished."]
    assert any(e["event"] == "turn_speech_cued" for e in events)


def test_two_requests_are_serialised_one_speaker_at_a_time():
    arb, now, delivered, events, _ = _arbiter()
    arb.submit_speech("First answer")
    assert len(delivered) == 1
    arb.submit_speech("Second answer")
    assert arb.flush() is False  # first is still speaking
    assert [d["text"] for d in delivered] == ["First answer"]
    assert any(e["event"] == "turn_speech_cued" for e in events)
    arb.on_speech_finished()
    assert [d["text"] for d in delivered] == ["First answer", "Second answer"]
    assert len({d["turn_id"] for d in delivered}) == 2
    arb.on_speech_finished()


def test_subagent_or_chunk_parts_aggregate_into_one_parent_response():
    arb, now, delivered, events, _ = _arbiter()
    turn = arb.register_turn(surface="development", kind="work", altitude="plan", depth="deep")
    arb.append_response_part(turn["id"], "Chunk A passed.")
    arb.append_response_part(turn["id"], "Chunk B passed.")
    arb.finish_response(turn["id"])
    assert arb.flush() is True
    assert len(delivered) == 1
    assert "Chunk A passed." in delivered[0]["text"] and "Chunk B passed." in delivered[0]["text"]
    assert delivered[0]["turn_id"] == turn["id"]


def test_stop_cancels_active_turn_and_leaves_independent_queued_turn():
    arb, now, delivered, events, interrupted = _arbiter()
    arb.submit_speech("First")
    turn_id = delivered[0]["turn_id"]
    arb.submit_speech("Queued second")
    arb.cancel_turn(turn_id)
    assert interrupted == [turn_id]
    assert any(e["event"] == "turn_superseded" for e in events)
    arb.on_speech_finished()
    assert [d["text"] for d in delivered] == ["First", "Queued second"]
    arb.on_speech_finished()


def test_followup_classification_steers_cancel_or_queues():
    arb, *_ = _arbiter()
    assert arb.classify_followup("stop", active_work_turn_id="t1") == "cancel"
    assert arb.classify_followup("actually target the settings page instead", active_work_turn_id="t1") == "steer"
    assert arb.classify_followup("what's the status?", active_work_turn_id="t1") == "queue"
    assert arb.classify_followup("also fix the footer", active_work_turn_id="t1") == "steer"
    assert arb.classify_followup("what's the status?") == "new_turn"


def test_capture_lock_applies_to_background_and_foreground_speech():
    arb, now, delivered, events, _ = _arbiter()
    arb.on_capture("capture", True)
    arb.submit_speech("Background notice", source="background:test")
    arb.submit_speech("Answer")
    assert delivered == []
    arb.on_capture("capture", False)
    now[0] += 2.5
    assert arb.flush() is True
    assert delivered[0]["text"] == "Background notice"
    arb.on_speech_finished()
    arb.flush()
    assert delivered[1]["text"] == "Answer"


def test_event_dispatch_holds_speak_event_during_dictation_and_releases():
    from distr.app.events import EventHandlerMixin

    now = [100.0]
    sent = []
    interrupted = []
    arb = TurnArbiter(
        clock=lambda: now[0],
        quiet_gap=2.5,
        schedule=lambda delay, callback: None,
        deliver=lambda payload: sent.append(payload),
        interrupt=lambda turn_id: interrupted.append(turn_id),
    )
    from distr.app.events_chat_audio_mixin import EventsChatAudioMixin

    app = SimpleNamespace(
        agent_event_queue=Queue(),
        _send_command_to_agent=Mock(),
        telegram_manager=None,
        _turn_arbiter=arb,
    )
    app._evt_stt_dictation = lambda event, data: None
    app._evt_actions = lambda event, data: EventsChatAudioMixin._evt_actions(app, event, data)
    EventHandlerMixin._dispatch_agent_event(app, "dictation_started", {})
    EventHandlerMixin._dispatch_agent_event(app, "speak_text_directly", {"text": "Work done"})
    assert sent == []
    EventHandlerMixin._dispatch_agent_event(app, "dictation_stopped", {})
    EventHandlerMixin._dispatch_agent_event(app, "dictation_processing_finished", {})
    now[0] += 2.5
    assert arb.flush() is True
    assert len(sent) == 1 and sent[0]["text"] == "Work done"

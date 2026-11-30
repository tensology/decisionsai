from unittest.mock import Mock
from distr.core.telegram_run_record import TelegramRunRecord


def record():
    manager = Mock()
    now = [100.0]
    batch = TelegramRunRecord(manager, clock=lambda: now[0], schedule=lambda delay, callback: None)
    return manager, now, batch


def test_start_progress_complete_batched_in_one_thread():
    manager, now, batch = record()
    batch.update("workflow:701", "start")
    batch.receipt("workflow:701", 901)
    for text in ["progress 1", "progress 2", "progress 3", "complete"]:
        batch.update("workflow:701", text)
    now[0] += 5
    batch.flush("workflow:701")
    assert manager.send_to_telegram.call_count == 1
    assert manager.edit_telegram_message.call_count == 1
    assert manager.edit_telegram_message.call_args.kwargs["message_id"] == 901
    assert all(text in manager.edit_telegram_message.call_args.args[0] for text in ["start", "progress 1", "progress 2", "progress 3", "complete"])


def test_text_independent_of_voice_hold():
    manager, now, batch = record()
    from distr.core.speech_turn_gate import SpeechTurnGate
    gate = SpeechTurnGate(schedule=lambda *a: None)
    gate.signal("capture", True)
    speech = Mock()
    gate.submit("start while voice is held", speech, source="background:test")
    speech.assert_not_called()
    batch.update("workflow:701", "start while voice is held")
    manager.send_to_telegram.assert_called_once()


def test_incomplete_and_failure_posted():
    manager, now, batch = record()
    batch.update("workflow:701", "INCOMPLETE: failed")
    assert "INCOMPLETE: failed" in manager.send_to_telegram.call_args.kwargs["text"]


def test_send_exception_never_breaks_run(caplog):
    manager, now, batch = record()
    manager.send_to_telegram.side_effect = RuntimeError("private transport details")
    batch.update("workflow:701", "start")
    assert "could not be posted" in caplog.text
    assert "private transport details" not in caplog.text


def test_send_exceptions_drop_batch_after_five_attempts(caplog):
    manager, now, batch = record()
    manager.send_to_telegram.side_effect = RuntimeError("private transport details")
    batch.update("workflow:701", "private batch content")
    for _ in range(10):
        now[0] += 5
        batch.flush("workflow:701")
    assert manager.send_to_telegram.call_count == 5
    assert batch.runs["workflow:701"]["pending"] == []
    assert "dropped after 5 attempts" in caplog.text
    assert "private" not in caplog.text
    manager.send_to_telegram.side_effect = None
    batch.update("workflow:701", "next batch")
    assert manager.send_to_telegram.call_count == 6


def test_failed_receipts_are_also_bounded(caplog):
    manager, now, batch = record()
    batch.update("workflow:701", "batch")
    for _ in range(5):
        now[0] += 5
        batch.receipt("workflow:701", failed=True)
    assert manager.send_to_telegram.call_count == 5
    assert not batch.runs["workflow:701"]["pending"]
    assert not batch.runs["workflow:701"]["waiting"]


def test_run_record_uses_real_queue_without_checkpoint_gate():
    from tests.telegram.test_telegram_delivery_stability import DummyTelegramSender
    sender = DummyTelegramSender()
    batch = TelegramRunRecord(sender, schedule=lambda *a: None)
    batch.update("workflow:701", "run_started: working")
    sender._process_message_queue()
    assert len(sender.websocket_attempts) == 1
    assert sender.websocket_attempts[0]["client_message_id"] == "run-record:workflow:701"
    batch.receipt("workflow:701", 901)
    assert batch.runs["workflow:701"]["root"] == 901

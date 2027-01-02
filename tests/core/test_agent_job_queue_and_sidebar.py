"""Regression tests for SendFileToTelegramTool desktop ask, AgentJobQueue, and desktop side panel cleanup."""

from __future__ import annotations

import queue
import time
from pathlib import Path

from distr.core.agent.job_queue import AgentJobQueue
from distr.core.agent.speech_gate_processor import SpeechCueBuffer
from distr.core.agent.tools.integrations.send_file_to_telegram import SendFileToTelegramTool


def test_send_file_to_telegram_allows_explicit_desktop_ask_even_with_caption(tmp_path):
    img = tmp_path / "gym.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    eq = queue.Queue()
    tool = SendFileToTelegramTool()
    tool._event_queue = eq

    import distr.core.actions.ipc_ack as ipc_ack

    original = ipc_ack.wait_for_ack
    ipc_ack.wait_for_ack = lambda *_a, **_k: {
        "ok": True,
        "message_id": "12",
        "file_path": str(img.resolve()),
    }
    try:
        result = tool._run(
            file_path=str(img),
            text="Here is the updated gym render.",
            last_user_message="okay do that and then send it to me on telegram",
        )
    finally:
        ipc_ack.wait_for_ack = original
    assert "File sent" in result
    assert "message_id=12" in result
    evt, payload = eq.get_nowait()
    assert evt == "send_file_to_telegram"
    assert payload["file_path"] == str(img.resolve())
    assert payload["explicit_artifact_intent"] is True


def test_agent_job_queue_executes_in_background_and_notifies(tmp_path):
    import threading

    out = tmp_path / "render.png"
    out.write_bytes(b"\x89PNG\r\n\x1a\n")
    eq = queue.Queue()
    q = AgentJobQueue(max_workers=1)
    finished = threading.Event()

    job = q.enqueue(
        "Image: backyard gym roof",
        lambda: {"success": True, "output_path": str(out), "summary": "Rendered cleanly"},
        kind="image",
        deliver_to_telegram=True,
        event_queue=eq,
        on_complete=lambda _job: finished.set(),
    )
    assert finished.wait(timeout=3.0)

    snap = q.snapshot()
    assert snap[0]["job_id"] == job.job_id
    assert snap[0]["status"] == "done"
    assert snap[0]["output_path"] == str(out)

    events = []
    while not eq.empty():
        events.append(eq.get_nowait())
    names = [name for name, _ in events]
    assert "send_file_to_telegram" in names
    assert "speak_text_directly" in names


def test_speech_cue_buffer_parks_during_dictation_and_cancels_on_agent_ptt():
    buf = SpeechCueBuffer()
    # Response starts while user is dictating -> parked, not dropped
    buf.begin_capture(tts_busy=False)
    assert buf.feed("start", "S", capture_active=True) == []
    assert buf.feed("text", "Your image is ready.", capture_active=True) == []
    assert buf.feed("end", "E", capture_active=True) == []
    buf.end_capture()
    assert buf.flush_ready() == ["S", "Your image is ready.", "E"]

    # Agent PTT interrupts and cancels parked speech
    buf.begin_capture(tts_busy=True)
    buf.feed("start", "S2", capture_active=True)
    buf.cancel()
    assert buf.flush_ready() == []

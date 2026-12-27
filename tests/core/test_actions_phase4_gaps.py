"""Phase 4 regression tests: direct semantic replay, synchronous tool ACK, auto-naming & warm pool."""

from __future__ import annotations

import json
import queue
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from pynput import keyboard as pynput_keyboard
from pynput import mouse as pynput_mouse


def test_player_worker_direct_semantic_step_execution():
    from distr.core.actions import player_worker
    from distr.core.actions.self_healing import ResolvedTarget

    mc = MagicMock()
    kc = MagicMock()
    pk, pb = set(), set()

    click_step = {
        "index": 1,
        "kind": "click",
        "summary": "Click Send",
        "params": {"x": 10, "y": 10, "button": "left"},
        "context": {"app": "Slack", "ax_role": "AXButton", "ax_title": "Send"},
    }
    with patch(
        "distr.core.actions.self_healing.resolve_step_target",
        return_value=ResolvedTarget(x=640, y=420, tier="tier1_ax"),
    ):
        outcome = player_worker._execute_semantic_step(click_step, kc, mc, pk, pb)
    assert outcome == "ok"
    assert mc.position == (640, 420)
    mc.click.assert_called_once_with(pynput_mouse.Button.left, 1)

    hotkey_step = {
        "index": 2,
        "kind": "hotkey",
        "params": {"keys": ["cmd", "c"]},
    }
    outcome2 = player_worker._execute_semantic_step(hotkey_step, kc, mc, pk, pb)
    assert outcome2 == "ok"
    assert not pk

    secret_step = {"index": 3, "kind": "prompt_secret", "params": {}}
    assert player_worker._execute_semantic_step(secret_step, kc, mc, pk, pb) == "paused_for_secret"


def test_synchronous_tool_ack_surfaces_real_host_errors():
    from distr.core.actions.ipc_ack import write_ack
    from distr.core.agent.tools.actions.start_recording import StartRecordingTool
    from distr.core.agent.tools.actions.stop_recording import StopRecordingTool

    q = queue.Queue()

    def responder():
        evt, payload = q.get(timeout=2)
        if evt == "start_action_recording":
            write_ack(payload.get("ack_id"), {"ok": False, "message": "Already recording."})
        elif evt == "stop_action_recording":
            write_ack(payload.get("ack_id"), {"ok": False, "message": "No recording is currently active."})

    t1 = threading.Thread(target=responder, daemon=True)
    t1.start()
    start_out = StartRecordingTool(event_queue=q)._run(text="start recording")
    t1.join(timeout=2)
    assert "Already recording." in start_out

    t2 = threading.Thread(target=responder, daemon=True)
    t2.start()
    stop_out = StopRecordingTool(event_queue=q)._run(text="stop recording")
    t2.join(timeout=2)
    assert "No recording is currently active." in stop_out


def test_recorder_host_auto_names_and_compiles_sidecar_on_stop(tmp_path):
    from distr.core.actions.recorder_host import ActionRecorderHost

    rec_name = "one-42.json"
    rec_path = tmp_path / rec_name
    rec_path.write_text(
        json.dumps({
            "01": {
                "type": "mouse",
                "details": "click, 200,200, left",
                "time_since_last_event": "0.10",
                "context": {"app": "Slack", "ax_role": "AXButton", "ax_title": "Compose"},
            },
            "02": {"type": "mouse", "details": "release, 200,200, left", "time_since_last_event": "0.02"},
        }),
        encoding="utf-8",
    )

    action = SimpleNamespace(
        id=42,
        title="one",
        additional_trigger_words="[]",
        recording_filename=None,
        modified_date=None,
    )
    session = MagicMock()
    session.query.return_value.get.return_value = action
    session.query.return_value.all.return_value = [action]

    fake_proc = MagicMock()
    fake_proc.stop.return_value = (rec_name, None)

    with patch("distr.core.actions.recorder_host.signal_manager") as sig_mock:
        host = ActionRecorderHost()
        host.recorder_process = fake_proc
        host.current_action_id = 42
        host.current_recording_filename = rec_name
        host._explicit_title_provided = False

        with patch("distr.core.actions.recorder_host.get_session") as gs:
            gs.return_value.__enter__.return_value = session
            with patch("distr.core.actions.recorder_host.RECORDINGS_DIR", str(tmp_path)):
                with patch("distr.core.actions.recorder_host.speak_text_directly_event_queue") as speak_mock:
                    host._stop_recording()

    # Sidecar compiled automatically
    sidecar = tmp_path / "one-42.steps.json"
    assert sidecar.is_file()
    # Placeholder "one" auto-renamed to descriptive title and blocking modal skipped
    assert action.title == "Workflow in Slack"
    sig_mock.waiting_for_action_name.emit.assert_not_called()
    speak_mock.assert_called_once()
    assert "Workflow in Slack" in speak_mock.call_args[0][0]


def test_warm_worker_pool_reuses_standby_and_shuts_down(tmp_path):
    from distr.core.actions.warm_worker import WarmWorkerPool

    dummy_script = tmp_path / "dummy_worker.py"
    dummy_script.write_text("import sys; sys.stdin.readline()\n", encoding="utf-8")

    pool = WarmWorkerPool()
    try:
        pool.prewarm(str(dummy_script), label="test_worker")
        # Wait briefly for background prewarm to populate standby
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and str(dummy_script) not in pool._standby:
            time.sleep(0.05)

        standby_proc = pool._standby.get(str(dummy_script))
        assert standby_proc is not None and standby_proc.poll() is None
        standby_pid = standby_proc.pid

        acquired = pool.acquire(str(dummy_script), label="test_worker", replenish=False)
        assert acquired.pid == standby_pid
        acquired.stdin.write("go\n")
        acquired.stdin.flush()
        acquired.wait(timeout=2)
    finally:
        pool.shutdown()

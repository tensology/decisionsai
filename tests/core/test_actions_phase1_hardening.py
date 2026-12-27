"""Phase 1 regression tests for hardened action recording, playback, and routing."""

from __future__ import annotations

import queue
import threading
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from pynput import keyboard as pynput_keyboard
from pynput import mouse as pynput_mouse


def test_extract_recording_title_inline_and_generic():
    from distr.core.actions.naming import extract_recording_title

    assert extract_recording_title("start recording action open slack") == "open slack"
    assert extract_recording_title("start recording an action called deploy staging") == "deploy staging"
    assert extract_recording_title("record action 'daily standup'") == "daily standup"
    assert extract_recording_title("start recording") is None
    assert extract_recording_title("start recording action") is None
    assert extract_recording_title("record an action please") is None


def test_recorder_session_compacts_moves_and_captures_scroll():
    from distr.core.actions.recorder_worker import RecordingSession

    sess = RecordingSession(move_min_interval_s=0.1, move_min_distance_px=20.0)
    sess.add_initial_position(0, 0)

    # 50 rapid jitter moves should be heavily compacted
    for i in range(50):
        sess.on_mouse_move(i % 5, i % 5)

    sess.on_mouse_click(100, 200, pynput_mouse.Button.left, True)
    sess.on_mouse_click(100, 200, pynput_mouse.Button.left, False)
    sess.on_mouse_scroll(100, 200, 0, -3)

    details = [ev["details"] for ev in sess.events.values()]
    move_events = [d for d in details if d.startswith("move,")]
    assert len(move_events) <= 2
    assert "click, 100,200, left" in details
    assert "release, 100,200, left" in details
    assert "scroll, 100,200, 0,-3" in details


def test_recorder_session_filters_escape_and_ctrl_space_and_resets_pause_time():
    from distr.core.actions.recorder_worker import RecordingSession

    sess = RecordingSession()
    sess.add_initial_position(10, 10)

    # Escape should never be recorded
    sess.on_kb_press(pynput_keyboard.Key.esc)
    sess.on_kb_release(pynput_keyboard.Key.esc)

    # Ctrl+Space should pop Press ctrl and suppress both releases
    sess.on_kb_press(pynput_keyboard.Key.ctrl_l)
    sess.on_kb_press(pynput_keyboard.Key.space)
    sess.on_kb_release(pynput_keyboard.Key.space)
    sess.on_kb_release(pynput_keyboard.Key.ctrl_l)

    assert len(sess.events) == 1  # only initial_position

    # Pause -> simulate 10s elapsed -> resume -> next event delta must be near 0
    assert sess.toggle_pause() is True
    sess.last_event_time = datetime.now() - timedelta(seconds=10)
    assert sess.toggle_pause() is False
    sess.on_kb_press(pynput_keyboard.KeyCode.from_char("a"))
    last_ev = list(sess.events.values())[-1]
    assert last_ev["details"] == "Press a"
    assert float(last_ev["time_since_last_event"]) < 1.0


def test_recorder_session_deduplicates_modifier_repeats_and_is_thread_safe():
    from distr.core.actions.recorder_worker import RecordingSession

    sess = RecordingSession()
    for _ in range(5):
        sess.on_kb_press(pynput_keyboard.Key.shift)
    sess.on_kb_release(pynput_keyboard.Key.shift)

    kb_details = [ev["details"] for ev in sess.events.values()]
    assert kb_details == ["Press shift", "Release shift"]

    # Concurrent clicks + key presses from 4 threads
    def worker(idx: int):
        for j in range(25):
            sess.on_mouse_scroll(idx, j, 0, 1)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(sess.events) == 2 + 100


def test_player_worker_scroll_and_release_all_and_interruptible_wait():
    from distr.core.actions import player_worker

    mc = MagicMock()
    kc = MagicMock()
    pressed_keys = {pynput_keyboard.Key.cmd}
    pressed_buttons = set()

    player_worker._handle_mouse(mc, "click, 50,60, left", False, pressed_buttons)
    assert pynput_mouse.Button.left in pressed_buttons
    player_worker._handle_mouse(mc, "scroll, 50,60, 0,-4", False, pressed_buttons)
    mc.scroll.assert_called_once_with(0, -4)

    player_worker._release_all(kc, mc, pressed_keys, pressed_buttons)
    kc.release.assert_called_once_with(pynput_keyboard.Key.cmd)
    mc.release.assert_called_once_with(pynput_mouse.Button.left)
    assert not pressed_keys
    assert not pressed_buttons

    with patch.object(player_worker, "_recv_blocking", return_value={"command": "stop"}):
        t0 = time.monotonic()
        msg = player_worker._wait_or_command(5.0)
        assert msg == {"command": "stop"}
        assert (time.monotonic() - t0) < 0.5


def test_recorder_host_countdown_cancellation_and_mic_preservation():
    from distr.core.actions.recorder_host import ActionRecorderHost

    overlay_mock = MagicMock()
    captured_cb = {}

    def fake_show_countdown(self_host, on_complete):
        self_host._countdown_overlay = overlay_mock
        captured_cb["cb"] = on_complete

    with patch("distr.core.actions.recorder_host.signal_manager") as sig_mock:
        host = ActionRecorderHost()
        with patch.object(ActionRecorderHost, "_show_countdown", fake_show_countdown):
            host._start_recording_for_action(7, "test-action")
            assert host.is_recording_active() is True
            assert host.get_recording_state()["recording_starting"] is True

            # Duplicate start during countdown must be ignored
            host._start_recording_for_action(8, "duplicate")
            assert host.current_action_id != 8

            # Stop during countdown cancels overlay and prevents late callback from starting
            with patch("distr.core.actions.recorder_host.speak_text_directly_event_queue"):
                host._stop_recording()
            overlay_mock.cancel.assert_called_once()
            assert host.is_recording_active() is False

            with patch.object(host, "_do_start_recording") as do_start_mock:
                captured_cb["cb"]()
                do_start_mock.assert_not_called()

        # Mic preservation: if listening was already True, stop must NOT turn it off
        with patch.object(host, "_get_current_listening_state", return_value=True):
            host._begin_recording_listening()
            assert host._listening_forced_for_recording is False
            host._end_recording_listening()
            sig_mock.voice_set_is_listening.emit.assert_not_called()

        # If listening was False, start turns it ON and stop turns it OFF
        with patch.object(host, "_get_current_listening_state", return_value=False):
            host._begin_recording_listening()
            assert host._listening_forced_for_recording is True
            sig_mock.voice_set_is_listening.emit.assert_called_with(True)
            host._end_recording_listening()
            sig_mock.voice_set_is_listening.emit.assert_called_with(False)


def test_fast_action_detector_and_tool_intents_for_actions():
    from distr.core.agent.services.llm.fast_action_detector import ActionType, detect_fast_action
    from distr.core.agent.tool_intents import forced_tool_names_for_text

    d1 = detect_fast_action("start recording action open slack")
    assert d1.action_type == ActionType.ACTION_START_RECORDING
    assert d1.tool_name == "start_recording"
    assert d1.response_type == "action_playback"
    assert d1.tool_args.get("text") == "start recording action open slack"

    d2 = detect_fast_action("record an action")
    assert d2.action_type == ActionType.ACTION_START_RECORDING
    assert d2.tool_name == "start_recording"

    d3 = detect_fast_action("stop recording")
    assert d3.action_type == ActionType.ACTION_STOP_RECORDING
    assert d3.response_type == "action_playback"

    d4 = detect_fast_action("stop the action")
    assert d4.action_type == ActionType.ACTION_STOP
    assert d4.tool_name == "stop_action"
    assert d4.response_type == "action_playback"

    assert "start_recording" in forced_tool_names_for_text("start recording action open slack")
    assert "stop_recording" in forced_tool_names_for_text("stop recording")
    assert "stop_action" in forced_tool_names_for_text("cancel the action")


def test_start_recording_tool_passes_inline_title():
    from distr.core.agent.tools.actions.start_recording import StartRecordingTool

    q = queue.Queue()
    tool = StartRecordingTool(event_queue=q)
    out = tool._run(text="start recording action open slack")
    assert "open slack" in out
    evt, payload = q.get_nowait()
    assert evt == "start_action_recording"
    assert payload["title"] == "open slack"
    assert payload.get("ack_id")


def test_play_action_tool_sends_action_id_and_rejects_weak_fuzzy(tmp_path):
    from distr.core.agent.tools.actions.play_action import PlayActionTool

    rec_file = tmp_path / "open-slack-5.json"
    rec_file.write_text("{}", encoding="utf-8")

    action_obj = SimpleNamespace(
        id=5,
        title="open slack",
        description="Opens Slack desktop",
        additional_trigger_words="[]",
        is_instruction=False,
        instruction_text=None,
        recording_filename="open-slack-5.json",
    )

    q = queue.Queue()
    tool = PlayActionTool(event_queue=q)

    # Exact match sends play_action_by_id with exact ID
    session = MagicMock()
    session.query.return_value.filter.return_value.first.return_value = action_obj
    with patch("distr.core.agent.tools.actions.play_action.get_session") as gs:
        gs.return_value.__enter__.return_value = session
        with patch("distr.core.agent.tools.actions.play_action.RECORDINGS_DIR", str(tmp_path)):
            out = tool._run(action_name="open slack")
    assert "Running action open slack" in out
    evt, payload = q.get_nowait()
    assert evt == "play_action_by_id"
    assert payload["action_id"] == 5

    # Weak fuzzy match (~0.62 similarity) must ask for clarification instead of executing
    session2 = MagicMock()
    session2.query.return_value.filter.return_value.first.return_value = None
    session2.query.return_value.all.return_value = [action_obj]
    with patch("distr.core.agent.tools.actions.play_action.get_session") as gs:
        gs.return_value.__enter__.return_value = session2
        out2 = tool._run(action_name="open slqzx")
    assert "Did you mean 'open slack'?" in out2
    assert q.empty()

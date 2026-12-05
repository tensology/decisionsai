"""Pytest entry point for the DecisionsAI Battlefield Evaluation & Regression Framework."""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

from distr.core.agent.input_mode import requested_input_mode
from distr.core.agent.services.llm.text_utils import humanize_tool_completion
from distr.core.evals import (
    classify_orchestrator_lane,
    format_scorecard,
    grade_response,
    harvest_conversation_mistakes,
    run_deterministic_suite,
    run_live_llm_suite,
)
from distr.core.evals.scenarios import LiveScenario
from distr.core.workflow import run_control


def test_deterministic_battlefield_suite_passes_100_percent():
    report = run_deterministic_suite()
    assert report.total >= 35
    assert report.failed_count == 0, format_scorecard(report)


def test_input_mode_handles_real_spoken_requests_and_whisper_homophones():
    assert requested_input_mode("Turn on continuous mode.") == "continuous"
    assert requested_input_mode("Okay, can you switch continuous mode to push to talk?") == "ptt"
    assert requested_input_mode("Switch to push the torque.") == "ptt"
    assert requested_input_mode("Hey Oracle, turn off continuous mode please.") == "ptt"
    assert requested_input_mode("Disable push to talk now.") == "continuous"
    # Non-requests must still be rejected so casual mentions do not flip the mic
    assert requested_input_mode("Why is continuous mode acting weird today?") is None


def test_media_control_reload_returns_human_message_not_robotic_fallback():
    assert humanize_tool_completion("media_control", "Refreshed the page.") == "Refreshed the page."
    assert humanize_tool_completion("media_control", "Refreshed Brave.") == "Refreshed Brave."
    assert humanize_tool_completion("media_control", "Turned the volume up.") == "Turned the volume up."


def test_run_control_publish_incomplete_humanizes_desktop_chat_notice(monkeypatch):
    captured = []
    monkeypatch.setattr(run_control, "persist_stop_packet", lambda r: None)
    monkeypatch.setattr(run_control, "_save_notice_routing", lambda r, d: d)
    monkeypatch.setattr("distr.core.kanban.realtime.publish_kanban_changed", lambda **kw: None)
    monkeypatch.setattr("distr.core.orchestration_events.emit_orchestration_event", lambda **kw: None)
    monkeypatch.setattr(
        run_control,
        "_route_stop_notice",
        lambda msg, report=None: captured.append(msg) or {"channel": "desktop", "state": "recorded", "failures": []},
    )
    report = {
        "execution_session_id": 1350,
        "state": "stale",
        "reason": "Run INCOMPLETE (stale).",
        "checkpoint_step_id": None,
        "elapsed_seconds": 588.255,
        "last_tool": {"name": "bash", "arguments": {"cmd": "pytest"}},
        "last_file": "/Users/demo/dev/app.py",
        "last_test": None,
    }
    run_control.publish_incomplete(report)
    assert len(captured) == 1
    grade = grade_response(captured[0], surface="tts")
    assert grade.passed, f"Notice leaked internals: {captured[0]!r} ({grade.violations})"


def test_harvester_extracts_and_anonymizes_real_failures(tmp_path):
    db_file = tmp_path / "settings.db"
    conn = sqlite3.connect(str(db_file))
    cur = conn.cursor()
    cur.execute("CREATE TABLE agent_conversations (chat_id INTEGER)")
    cur.execute("CREATE TABLE chats (id INTEGER PRIMARY KEY, parent_id INTEGER, input TEXT, response TEXT, params TEXT, created_date TEXT)")
    cur.execute("CREATE TABLE chat_turn_events (id INTEGER PRIMARY KEY, turn_id INTEGER, event_type TEXT, status TEXT, title TEXT, summary TEXT, created_date TEXT)")
    cur.execute("INSERT INTO agent_conversations VALUES (10)")
    cur.execute(
        "INSERT INTO chats VALUES (11, 10, ?, ?, ?, datetime('now'))",
        ("Check email from roland@secret.org", "", '{"source_platform": "remote"}'),
    )
    cur.execute(
        "INSERT INTO chats VALUES (12, 10, ?, ?, ?, datetime('now'))",
        ("Reload.", "Execution #99 INCOMPLETE (failed). Checkpoint step: unavailable. /Users/demo/secret.py", "{}"),
    )
    cur.execute(
        "INSERT INTO chat_turn_events VALUES (1, 11, 'turn_failed', 'failed', 'Provider run incomplete', 'Run INCOMPLETE (interrupted).', datetime('now'))"
    )
    conn.commit()
    conn.close()

    harvested = harvest_conversation_mistakes(db_path=db_file, days=7)
    assert len(harvested) == 2
    by_turn = {h.turn_id: h for h in harvested}
    assert "empty_response" in by_turn[11].categories
    assert "tool_or_turn_failure" in by_turn[11].categories
    assert "[EMAIL]" in by_turn[11].user_input and "roland@secret.org" not in by_turn[11].user_input
    assert "readability_leak" in by_turn[12].categories
    assert "[LOCAL_PATH]" in by_turn[12].assistant_response and "/Users/demo" not in by_turn[12].assistant_response


def test_live_llm_runner_executes_sandboxed_tool_loop_and_grades():
    class FakeCompletions:
        def __init__(self):
            self.step = 0

        def create(self, **kwargs):
            self.step += 1
            if self.step == 1:
                tc = SimpleNamespace(
                    id="call_1",
                    function=SimpleNamespace(name="google_workspace", arguments=json.dumps({"action": "check_inbox", "query": "Roland"})),
                )
                return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[tc]))])
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="I found an email from Roland about the voucher recovery summary for Friday.",
                            tool_calls=[],
                        )
                    )
                ]
            )

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    scenario = LiveScenario(
        id="unit_live_gmail",
        category="direct_task",
        turns=("Find the email from Roland in my Gmail.",),
        expected_lane="direct_task",
        required_tools=("google_workspace",),
        forbidden_tools=("tensology_workspace",),
        must_contain_any=("roland", "voucher"),
    )
    report = run_live_llm_suite([scenario], client_factory=lambda _: (fake_client, "fake-model"))
    assert report.passed_count == 1 and report.failed_count == 0
    assert report.results[0].metadata["called_tools"] == ["google_workspace"]


def test_orchestrator_lane_differentiation_summary():
    assert classify_orchestrator_lane("Tell me a joke.").lane == "conversation"
    assert classify_orchestrator_lane("Check my Gmail for Dad's mail.").lane == "direct_task"
    assert classify_orchestrator_lane("Fix the Storefront voucher bounce bug.").lane == "project_pipeline"
    assert classify_orchestrator_lane("New bounced voucher email", is_proactive_trigger=True).lane == "initiative"


def test_spotify_and_music_controls_route_and_execute_via_macos_applescript(monkeypatch):
    from distr.core.agent.services.llm.fast_action_detector import FastActionDetector
    from distr.core.agent.tool_relevance import intent_tool_names
    from distr.core.agent.tools.media import media_control as mc_mod

    det = FastActionDetector()
    for text, expected_action, expected_app in (
        ("Okay, play Spotify.", "play", "Spotify"),
        ("It's not playing. Play Spotify.", "play", "Spotify"),
        ("Can you play, play, play Spotify?", "play", "Spotify"),
        ("Can you pause the music?", "pause", ""),
        ("Stop the music.", "stop", ""),
        ("Skip this song on Spotify.", "next_track", "Spotify"),
        ("Previous song please.", "previous_track", ""),
    ):
        found = det.detect(text)
        assert found.tool_name == "media_control", f"{text!r} -> {found}"
        assert found.tool_args["action"] == expected_action
        assert found.tool_args.get("target_app", "") == expected_app

    # Guard: workflow stop must NOT be hijacked by media_control
    wf = det.detect("Stop the workflow run.")
    assert wf.tool_name != "media_control"

    # LLM fallback pinning: complex sentences mentioning Spotify still expose media_control
    assert "media_control" in intent_tool_names("Pause Spotify and tell me what is on my calendar.")

    # Verify native macOS AppleScript execution is non-toggling (explicit play / pause)
    scripts = []
    monkeypatch.setattr(mc_mod.sys, "platform", "darwin")
    tool = mc_mod.MediaControlTool()
    monkeypatch.setattr(tool, "_macos_app_running", lambda app: app == "Spotify")

    def fake_osa(script, timeout=6.0):
        scripts.append(script)
        if "play" in script:
            return True, "Everlong by Foo Fighters"
        return True, ""

    monkeypatch.setattr(tool, "_run_osascript", fake_osa)
    play_res = tool._run(action="play", target_app="Spotify")
    assert play_res == "Playing Everlong by Foo Fighters on Spotify."
    assert humanize_tool_completion("media_control", play_res) == play_res
    assert 'tell application "Spotify"' in scripts[-1] and "play" in scripts[-1]

    pause_res = tool._run(action="pause")
    assert pause_res == "Paused Spotify."
    assert humanize_tool_completion("media_control", pause_res) == "Paused Spotify."
    assert 'tell application "Spotify" to pause' in scripts[-1]

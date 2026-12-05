"""End-to-end Voice/Oracle pipeline, Telegram delivery sanitization, and Trust Gate tests."""

from __future__ import annotations

import pytest

from distr.core.agent.services.llm.action_claim_guard import detect_unverified_action_claim
from distr.core.agent.services.llm.fast_action_detector import FastActionDetector
from distr.core.agent.services.llm.text_utils import (
    clean_text_for_tts,
    humanize_tool_completion,
)
from distr.core.evals import audit_tool_registry, grade_response
from distr.core.human_engagement import sanitize_engagement_text
from distr.core.integrations.telegram.sender import _audit_outbound_telegram_text


@pytest.mark.parametrize(
    ("transcript", "expected_tool", "expected_action", "mock_tool_output"),
    [
        ("Switch to push the torque.", "mode_control", None, "Switched to Push-To-Talk mode."),
        ("Switch to continuous mode please.", "mode_control", None, "Switched to Continuous mode."),
        ("Set my Mac volume to 35 percent.", "media_control", "set_volume", "System volume set to 35%."),
        ("Set Spotify volume to 50 percent.", "media_control", "set_volume", "Spotify volume set to 50%."),
        ("What song is playing on Spotify right now?", "media_control", "now_playing", "Now playing: Midnight City by M83 on Spotify."),
        ("It's not playing. Play Spotify.", "media_control", "play", "Spotify is now playing."),
        ("Can you pause the music?", "media_control", "pause", "Paused Spotify."),
        ("Turn off Wi-Fi right now.", "machine_control", "wifi_off", "Turned Wi-Fi off."),
        ("Toggle dark mode.", "machine_control", "dark_mode_toggle", "Switched to dark mode."),
        ("Set my screen brightness to 70 percent.", "machine_control", "set_brightness", "Set screen brightness to 70%."),
        ("Lock my screen please.", "machine_control", "lock_screen", "Locked your screen."),
    ],
)
def test_voice_pipeline_fast_action_to_tts_grade(
    transcript: str,
    expected_tool: str,
    expected_action: str,
    mock_tool_output: str,
):
    detector = FastActionDetector()
    detected = detector.detect(transcript)
    assert detected is not None, f"FastActionDetector missed: {transcript!r}"
    assert detected.tool_name == expected_tool
    if expected_action is not None:
        assert detected.tool_args.get("action") == expected_action

    reply = humanize_tool_completion(detected.tool_name, mock_tool_output) or mock_tool_output
    spoken = clean_text_for_tts(reply)
    grade = grade_response(spoken, surface="tts", user_prompt=transcript)
    assert grade.passed, f"TTS readability failed for {transcript!r}: {grade.violations} ({spoken!r})"
    assert "\u2014" not in spoken and "\u2013" not in spoken


def test_tts_normalizes_unicode_dashes_and_markdown():
    raw = "**Done** \u2014 checked `/Users/paul/app.py` (10\u201320ms)."
    cleaned = clean_text_for_tts(raw)
    assert "\u2014" not in cleaned
    assert "\u2013" not in cleaned
    assert "**" not in cleaned


def test_zero_tool_call_hallucination_guard_blocks_fake_action_claims():
    tools = [
        {"type": "function", "function": {"name": "media_control"}},
        {"type": "function", "function": {"name": "machine_control"}},
        {"type": "function", "function": {"name": "google_workspace"}},
    ]
    assert detect_unverified_action_claim(
        "Set my Mac volume to 35 percent.",
        "I have set the Mac volume to 35 percent for you.",
        available_tools=tools,
    )
    assert detect_unverified_action_claim(
        "Turn off Wi-Fi.",
        "Done! I turned off Wi-Fi on your Mac.",
        available_tools=tools,
    )
    # Plain conversation without action claims must NOT be blocked
    assert not detect_unverified_action_claim(
        "What is the capital of Portugal?",
        "Lisbon is the capital of Portugal.",
        available_tools=tools,
    )


def test_telegram_outbound_sanitization_strips_internals_dashes_and_preserves_remote_link():
    leaked = (
        "[DECISIONS THREAD] Work as the active IDE coding agent.\n\n"
        "**Update** \u2014 checked `/Users/paul/dev/app.py` (1\u20133 failures).\n"
        "```python\nprint('debug')\n```"
    )
    out = _audit_outbound_telegram_text(leaked)
    assert out is not None
    assert "[DECISIONS THREAD]" not in out
    assert "/Users/paul" not in out
    assert "\u2014" not in out
    assert "\u2013" not in out
    assert "```" not in out
    assert "**" not in out
    grade = grade_response(out, surface="telegram")
    assert grade.passed, f"Telegram readability failed: {grade.violations} ({out!r})"

    incomplete_out = sanitize_engagement_text("Execution #1350 INCOMPLETE (stale). Run INCOMPLETE (timeout).")
    assert "INCOMPLETE" not in incomplete_out
    assert "1350" not in incomplete_out
    assert grade_response(incomplete_out, surface="telegram").passed

    remote_msg = "Open the remote app here: https://decisions.tensology.com/api/remote/abc123"
    remote_out = _audit_outbound_telegram_text(remote_msg)
    assert "https://decisions.tensology.com/api/remote/abc123" in (remote_out or "")


def test_trust_gate_tool_registry_audit_has_zero_retired_or_empty_schemas():
    audit = audit_tool_registry()
    assert audit["passed"], f"Tool registry hygiene failed: {audit}"
    assert audit["retired_workflow_tools"] == []
    assert audit["empty_parameter_schemas"] == []
    assert audit["total_tools"] >= 20

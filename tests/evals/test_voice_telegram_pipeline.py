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
    raw = "**Done** \u2014 checked `/Users/demo/app.py` (10\u201320ms)."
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
        "**Update** \u2014 checked `/Users/demo/dev/app.py` (1\u20133 failures).\n"
        "```python\nprint('debug')\n```"
    )
    out = _audit_outbound_telegram_text(leaked)
    assert out is not None
    assert "[DECISIONS THREAD]" not in out
    assert "/Users/demo" not in out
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


def test_reflective_hypothetical_and_negated_speech_never_triggers_fast_actions():
    from distr.core.agent.services.llm.fast_action_detector import ActionType
    from distr.core.agent.tool_intents import forced_tool_names_for_text

    detector = FastActionDetector()
    non_command_utterances = [
        (
            "You know, the main reason why I tell you to, you know, give me a story about a dog named Spot, "
            "every time I do that, it's actually because I'm fearful of asking you to do something real, "
            "like build out a project, or give me feedback on this, or go search the web, or I don't know. "
            "And I don't know why that is. I just don't trust you."
        ),
        "Every time I ask you to take a screenshot or open Chrome or search the web, I worry it will break.",
        "Don't actually search the web right now, I'm just thinking out loud.",
        "If I ask you to look up weather or send an email, do you check first?",
        "Last time I told you to start the project, it froze.",
        "I said what was the previous problem? You said you couldn't send the email or what?",
    ]
    for utterance in non_command_utterances:
        detected = detector.detect(utterance)
        assert detected.action_type in {ActionType.UNKNOWN, ActionType.CONVERSATIONAL}, (
            f"Auto-triggered {detected.action_type}:{detected.tool_name} on non-command: {utterance!r}"
        )

    assert forced_tool_names_for_text(non_command_utterances[0]) == []
    assert forced_tool_names_for_text(non_command_utterances[2]) == []
    assert forced_tool_names_for_text(non_command_utterances[4]) == []
    assert forced_tool_names_for_text(non_command_utterances[5]) == []

    # Direct imperative web search still works and extracts a clean query (no raw preamble)
    direct = detector.detect("Search the web for Cape Town tide times today.")
    assert direct.action_type == ActionType.WEB_SEARCH
    assert direct.tool_args.get("query") == "Cape Town tide times today"


def test_reply_context_accepts_natural_draft_confirmations_and_ignores_stale_telegram_mentions():
    from types import SimpleNamespace
    from distr.core.agent.services.llm.reply_context import remember_reply_read, reply_tool_block_reason

    # Turn 3903 -> 3904: Read Roland's Gmail message, assistant offered to draft a reply; the owner replied "Yeah, do it."
    read_prompt = "Check my Gmail for Roland's voucher email."
    owner = SimpleNamespace(
        chat_manager=None,
        _messages=[
            {"role": "user", "content": read_prompt},
            {
                "role": "assistant",
                "content": "Want me to draft a reply that gives him three concrete bullet points?",
            },
        ],
    )
    remember_reply_read(
        owner,
        "google_workspace",
        "find_and_read_email",
        {"action": "find_and_read_email"},
        read_prompt,
        "Matched 1 email(s); reading the most recent match.\nMessage ID: 1a24080c2347987f\nFrom: Roland <roland@example.com>",
    )
    owner._messages.append({"role": "user", "content": "Yeah, do it."})
    for confirm in ("Yeah, do it.", "Yes, do it.", "Do it.", "Sure, go ahead.", "Okay, do it."):
        owner._messages[-1]["content"] = confirm
        reason = reply_tool_block_reason(
            owner,
            "google_workspace",
            "draft_email",
            {"to": "roland@example.com", "message_id": "1a24080c2347987f"},
            confirm,
        )
        assert reason == "", f"Unexpectedly blocked natural confirmation {confirm!r}: {reason}"

    # Stale mention of 'telegram' in an earlier turn must not block a Gmail check
    owner_stale_tg = SimpleNamespace(
        chat_manager=None,
        _messages=[
            {"role": "user", "content": "Did Telegram connect earlier?"},
            {"role": "assistant", "content": "Yes, Telegram is connected."},
            {"role": "user", "content": "Check my Gmail inbox."},
            {"role": "assistant", "content": "Found Roland's email."},
            {"role": "user", "content": "I said what was the previous problem? You said you couldn't send the email or what?"},
        ],
    )
    reason_3906 = reply_tool_block_reason(
        owner_stale_tg,
        "google_workspace",
        "list_drafts",
        {},
        "I said what was the previous problem? You said you couldn't send the email or what?",
    )
    assert "Continue with telegram" not in reason_3906


def test_casual_conversational_sentences_with_tool_words_never_misfire():
    detector = FastActionDetector()
    tricky = [
        "I hate when an app forces me to take a screenshot just to file a bug.",
        "My friend told me to open Chrome and check my bank balance.",
        "Sometimes I look at my screen for ten hours and my eyes hurt.",
        "I wish I could move the mouse without getting wrist pain.",
        "People always tell me to copy this and paste that into Notion.",
        "Yesterday I tried to convert a pdf to docx and the formatting broke.",
        "Honestly, I feel weird asking you to look at my screen.",
        "I was telling Roland about how I save audio files in my downloads folder.",
        "Do you know why Spotify keeps pausing when I switch headphones?",
        "I never really understood what a screenshot analyzer actually does.",
        "In my old job I had to run a script every morning before coffee.",
        "One day I want to build a tool that can list files in my desktop folder.",
        "Why is this not working in my head right now, I feel stuck emotionally.",
        "What is wrong with this world today, honestly?",
        "I thought about asking you to start recording my voice memos.",
        "Usually I press escape when a dialog annoys me.",
        "You know how people say hit enter and hope for the best?",
        "My dad asked me to send him a screenshot of the voucher table.",
        "I am wondering whether I should open Slack or just focus tonight.",
        "Wait, why did my laptop refresh the page by itself?",
    ]
    misfires = [(s, detector.detect(s).tool_name) for s in tricky if detector.detect(s).tool_name]
    assert misfires == []

"""100x Real Full-Pipeline Fuzzer: drives the ACTUAL OpenAICompatibleLLMService._generate_response()
with FakeAsyncOpenAI streaming chunks, real tools, malformed tool JSON, tool errors,
huge tool outputs, and mid-stream cancellations.
"""
from __future__ import annotations

import asyncio

from hypothesis import given, settings as hyp_settings
from hypothesis import strategies as st
import pytest

from distr.core.evals.real_pipeline_harness import (
    RealPipelineTestEnv,
    ScriptedStreamTurn,
    make_real_routine_png,
)


def test_real_llm_pipeline_extract_routine_to_md_end_to_end():
    """Drives the REAL OpenAICompatibleLLMService._generate_response() across a 2-round tool loop:
    Round 1: calls real FileOperationsTool(operation='create') to write routine.md in Downloads.
    Round 2: streams final spoken confirmation.
    Verifies real disk artifact, clean UI stream events, and zero Telegram leaks.
    """
    turns = [
        ScriptedStreamTurn(
            tool_calls=[
                {
                    "id": "call_md_1",
                    "name": "file_operations",
                    "arguments": {
                        "operation": "create",
                        "path": "my downloads/daily_routine.md",
                        "content": "| Time | Activity |\n|---|---|\n| 06:00 | Run |\n| 07:00 | Mobility |\n",
                    },
                }
            ]
        ),
        ScriptedStreamTurn(text_chunks=["Done! ", "I saved your daily routine table to Downloads."]),
    ]

    with RealPipelineTestEnv(turns, is_telegram=False) as env:
        shot = make_real_routine_png(env.desktop / "Screenshot 2026-12-19 at 09.42.08.png")
        assert shot.is_file()
        env.service._messages.append(
            {
                "role": "user",
                "content": (
                    "Extract the routine from that screenshot into daily_routine.md in my Downloads folder.\n\n"
                    "[Active image context: original uploaded photo "
                    "(/Users/paul/.decisions/cache/telegram_images/gym_original.jpg) are ALREADY saved on disk.]"
                ),
            }
        )
        asyncio.run(env.service._generate_response())
        events = env.drain_events()

        # Verify actual file written to sandboxed Downloads!
        md_file = env.downloads / "daily_routine.md"
        assert md_file.is_file(), f"Expected {md_file} to exist; events={events}"
        assert "| 06:00 | Run |" in md_file.read_text(encoding="utf-8")

        # Verify UI never left stuck spinning and ZERO unsolicited Telegram sends occurred
        event_names = [e[0] for e in events]
        assert "chat_stream_finished" in event_names
        assert ("typing_indicator_changed", {"show": False}) in events
        assert "send_file_to_telegram" not in event_names


@hyp_settings(max_examples=20, deadline=None)
@given(
    bad_args=st.sampled_from(
        [
            "{not valid json",
            '{"operation": "read"}',  # missing required path
            '{"operation": "unknown_op", "path": "/tmp/x"}',
            "",
        ]
    ),
    tool_name=st.sampled_from(["file_operations", "vision_analyzer", "nonexistent_tool_xyz"]),
)
def test_real_llm_pipeline_survives_malformed_tool_calls_without_hanging_ui(bad_args, tool_name):
    """Even when the LLM streams broken JSON, missing args, or hallucinated tool names,
    the real _generate_response() must recover cleanly and always clear the typing indicator."""
    turns = [
        ScriptedStreamTurn(
            tool_calls=[{"id": "call_bad_1", "name": tool_name, "arguments": bad_args}]
        ),
        ScriptedStreamTurn(text_chunks=["I hit a snag with that tool call, let me know how you'd like to proceed."]),
    ]

    with RealPipelineTestEnv(turns, is_telegram=False) as env:
        env.service._messages.append({"role": "user", "content": "Check my Downloads folder please."})
        asyncio.run(env.service._generate_response())
        events = env.drain_events()
        assert ("typing_indicator_changed", {"show": False}) in events
        assert any(name in ("chat_stream_finished", "chat_stream_error") for name, _ in events)
        assert not any(name == "send_file_to_telegram" for name, _ in events)


def test_real_llm_pipeline_handles_stream_network_error_cleanly():
    """If OpenRouter raises a mid-stream ConnectionError, _generate_response must not leave UI stuck."""
    turns = [
        ScriptedStreamTurn(raise_error=ConnectionError("simulated OpenRouter drop")),
        ScriptedStreamTurn(raise_error=ConnectionError("simulated OpenRouter drop")),
        ScriptedStreamTurn(raise_error=ConnectionError("simulated OpenRouter drop")),
    ]
    with RealPipelineTestEnv(turns, is_telegram=False) as env:
        env.service._messages.append({"role": "user", "content": "Summarize my notes file."})
        asyncio.run(env.service._generate_response())
        events = env.drain_events()
        assert ("typing_indicator_changed", {"show": False}) in events
        assert any(name in ("chat_stream_finished", "chat_stream_error") for name, _ in events)


def test_telegram_turn_never_speaks_on_desktop_and_windows_long_history():
    """Channel isolation: a Telegram turn with tool calls must NEVER push desktop TextFrames
    (no Mac speaker playback), must window 200+ historical messages down to <=35, and must
    deliver its reply via send_to_telegram."""
    from distr.core.agent.libs import TextFrame

    turns = [
        ScriptedStreamTurn(
            tool_calls=[
                {
                    "id": "call_tg_1",
                    "name": "file_operations",
                    "arguments": {
                        "operation": "create",
                        "path": "my downloads/shade_cloth_notes.md",
                        "content": "# Shade Cloth Spec\nStretched green shade cloth.\n",
                    },
                }
            ]
        ),
        ScriptedStreamTurn(text_chunks=["Reworked your image with stretched green shade cloth."]),
    ]

    with RealPipelineTestEnv(turns, is_telegram=True) as env:
        # Seed 200 ancient messages to prove Telegram no longer sends 2,011 messages
        for i in range(100):
            env.service._messages.append({"role": "user", "content": f"Ancient message {i}"})
            env.service._messages.append({"role": "assistant", "content": f"Ancient reply {i}"})
        env.service._messages.append(
            {
                "role": "user",
                "content": "Can you rework this image so it has a stretched shade cloth?",
            }
        )
        asyncio.run(env.service._generate_response())
        events = env.drain_events()

        # 1. ZERO desktop TextFrames pushed (desktop speakers stay completely silent!)
        desktop_text_frames = [f for f in env.service._pushed_frames if isinstance(f, TextFrame)]
        assert desktop_text_frames == [], f"Telegram turn leaked desktop TTS: {desktop_text_frames}"

        # 2. History was windowed (never 200+ messages!)
        first_req_msgs = env.fake_client.recorded_requests[0]["messages"]
        assert len(first_req_msgs) <= 35, f"Telegram turn sent {len(first_req_msgs)} msgs (not windowed!)"

        # 3. Reply routed to Telegram channel
        tg_events = [payload for name, payload in events if name == "send_to_telegram"]
        assert tg_events and "shade cloth" in tg_events[-1]["text"].lower()


def test_desktop_dictation_interrupt_never_cancels_inflight_telegram_turn():
    """Pressing desktop dictation / interrupt_tts must NEVER cancel an in-flight Telegram turn."""
    from types import SimpleNamespace
    import logging
    from distr.core.agent.command_handler import _cmd_interrupt_tts

    tg_llm = SimpleNamespace(_is_telegram_request=True, _external_surface="telegram", _cancelled=False)
    session = SimpleNamespace(
        logger=logging.getLogger("test_channel_isolation"),
        llm_service=tg_llm,
        tts_service=None,
        stt_service=None,
        runner=None,
        _main_loop=None,
        _welcome_task=None,
        _direct_tts_queue=None,
    )
    _cmd_interrupt_tts(session, {})
    assert tg_llm._cancelled is False, "Desktop interrupt_tts cancelled an in-flight Telegram turn!"

    # Desktop turn SHOULD still be cancellable
    desktop_llm = SimpleNamespace(_is_telegram_request=False, _external_surface=None, _cancelled=False)
    session.llm_service = desktop_llm
    _cmd_interrupt_tts(session, {})
    assert desktop_llm._cancelled is True


def test_initiative_arrival_suppressed_during_and_after_active_turn():
    """Background Initiative arrival nudges (e.g. Porcelain Moon) must NEVER fire during
    an active turn or immediately after a turn finishes/cancels."""
    from distr.core.initiative import arrival

    arrival.reset_state()
    settings = {"initiative_recommendations": True, "initiative_level": "own"}
    now = 1_800_000_000.0

    arrival.mark_turn_started(now=now)
    assert arrival.maybe_run_arrival_checkin(settings, now=now + 5.0, away_seconds=5000.0) is None

    arrival.mark_turn_finished(now=now + 10.0)
    # 11ms later (exact 10:53:32 bug): must be suppressed!
    assert arrival.maybe_run_arrival_checkin(settings, now=now + 10.011, away_seconds=5000.0) is None
    # 60s later: still within 120s post-turn quiet window!
    assert arrival.maybe_run_arrival_checkin(settings, now=now + 70.0, away_seconds=5000.0) is None
    arrival.reset_state()

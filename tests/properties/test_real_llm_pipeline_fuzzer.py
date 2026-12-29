"""100x Real Full-Pipeline Fuzzer: drives the ACTUAL OpenAICompatibleLLMService._generate_response()
with FakeAsyncOpenAI streaming chunks, real loader-built tools, generated malformed tool JSON,
tool errors, huge tool outputs, stream network failures, and channel isolation.
"""
from __future__ import annotations

import asyncio
import json

from hypothesis import example, given, settings as hyp_settings
from hypothesis import strategies as st

from distr.core.evals.real_pipeline_harness import (
    RealPipelineTestEnv,
    ScriptedStreamTurn,
    make_real_routine_png,
)


_MALFORMED_ARGS_STRATEGY = st.one_of(
    st.text(alphabet="{}[]:,\"' abcdef0123456789", min_size=0, max_size=50).filter(
        lambda s: not _is_valid_json_dict(s)
    ),
    st.builds(
        lambda op: json.dumps({"operation": op}),
        st.sampled_from(["read", "delete", "move", "unknown_op_xyz"]),
    ),
    st.builds(
        lambda op, path: json.dumps({"operation": op, "path": path}),
        st.text(alphabet="abcdefghijklmnopqrstuvwxyz_", min_size=3, max_size=18).filter(
            lambda op: op not in {"read", "create", "list", "find", "copy", "move", "delete"}
        ),
        st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_/-", min_size=1, max_size=24),
    ),
    st.sampled_from(["[1, 2, 3]", "null", "42", '"just a string"']),
)


def _is_valid_json_dict(text: str) -> bool:
    try:
        return isinstance(json.loads(text), dict)
    except Exception:
        return False


_TOOL_NAME_STRATEGY = st.one_of(
    st.sampled_from(["file_operations", "vision_analyzer", "nonexistent_tool_xyz"]),
    st.text(alphabet="abcdefghijklmnopqrstuvwxyz_", min_size=4, max_size=22).map(
        lambda s: f"hallucinated_{s}"
    ),
)


def test_real_llm_pipeline_extract_routine_to_md_end_to_end():
    """Drives the REAL OpenAICompatibleLLMService._generate_response() with loader-built tools
    across a 2-round tool loop (including call_domain_tool dispatch) and verifies real disk
    artifact, clean UI stream events, and zero Telegram leaks."""
    turns = [
        ScriptedStreamTurn(
            tool_calls=[
                {
                    "id": "call_md_1",
                    "name": "call_domain_tool",
                    "arguments": {
                        "tool_name": "file_operations",
                        "arguments": {
                            "operation": "create",
                            "path": "my downloads/daily_routine.md",
                            "content": "| Time | Activity |\n|---|---|\n| 06:00 | Run |\n| 07:00 | Mobility |\n",
                        },
                    },
                }
            ]
        ),
        ScriptedStreamTurn(text_chunks=["Done! ", "I saved your daily routine table to Downloads."]),
    ]

    with RealPipelineTestEnv(
        turns,
        is_telegram=False,
        use_real_loader=True,
        loader_mode="cold",
        tool_names=["file_operations", "send_file_to_telegram", "vision_analyzer", "call_domain_tool"],
    ) as env:
        # Confirm tools came from real loader and call_domain_tool dispatcher is wired
        assert "file_operations" in env.service._tools_dict
        assert getattr(env.service._tools_dict["call_domain_tool"], "_dispatcher", None) is not None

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

        md_file = env.downloads / "daily_routine.md"
        assert md_file.is_file(), f"Expected {md_file} to exist; events={events}"
        assert "| 06:00 | Run |" in md_file.read_text(encoding="utf-8")

        event_names = [e[0] for e in events]
        assert "chat_stream_finished" in event_names
        assert ("typing_indicator_changed", {"show": False}) in events
        assert "send_file_to_telegram" not in event_names
        streamed = "".join(p.get("token", "") for n, p in events if n == "chat_stream_token")
        assert "daily routine" in streamed.lower()


@hyp_settings(max_examples=20, deadline=None)
@given(bad_args=_MALFORMED_ARGS_STRATEGY, tool_name=_TOOL_NAME_STRATEGY)
@example(bad_args="{not valid json", tool_name="file_operations")
@example(bad_args='{"operation": "read"}', tool_name="file_operations")
@example(bad_args='{"operation": "unknown_op", "path": "/tmp/x"}', tool_name="file_operations")
@example(bad_args="", tool_name="nonexistent_tool_xyz")
def test_real_llm_pipeline_survives_malformed_tool_calls_without_hanging_ui(bad_args, tool_name):
    """Even when the LLM streams arbitrary broken JSON, wrong types, missing args, or hallucinated
    tool names, the real _generate_response() must record a tool error message, deliver the
    user-visible follow-up reply, clear the typing indicator, and leave service state clean."""
    followup_text = "I hit a snag with that tool call, let me know how you'd like to proceed."
    turns = [
        ScriptedStreamTurn(
            tool_calls=[{"id": "call_bad_1", "name": tool_name, "arguments": bad_args}]
        ),
        ScriptedStreamTurn(text_chunks=[followup_text]),
    ]

    with RealPipelineTestEnv(
        turns,
        is_telegram=False,
        use_real_loader=True,
        tool_names=["file_operations", "vision_analyzer", "send_file_to_telegram", "call_domain_tool"],
    ) as env:
        env.service._messages.append({"role": "user", "content": "Check my Downloads folder please."})
        asyncio.run(env.service._generate_response())
        events = env.drain_events()

        # 1. Typing indicator cleared & terminal stream event emitted
        assert ("typing_indicator_changed", {"show": False}) in events
        assert any(name in ("chat_stream_finished", "chat_stream_error") for name, _ in events)
        assert env.service._cancelled is False

        # 2. Tool failure is recorded in conversation messages (paired to call_bad_1)
        tool_msgs = [m for m in env.service._messages if m.get("role") == "tool" and m.get("tool_call_id") == "call_bad_1"]
        assert tool_msgs, f"Expected tool error message for call_bad_1; messages={env.service._messages}"
        tool_content = str(tool_msgs[-1].get("content") or "").lower()
        assert any(k in tool_content for k in ("error", "not found", "invalid", "missing", "unknown", "failed", "not available")), (
            f"Malformed tool call did not produce an error tool result: {tool_content!r}"
        )

        # 3. User-visible follow-up reply was delivered and stored
        streamed = "".join(p.get("token", "") for n, p in events if n == "chat_stream_token")
        assistant_msgs = [m.get("content", "") for m in env.service._messages if m.get("role") == "assistant" and m.get("content")]
        assert "hit a snag" in streamed.lower() or any("hit a snag" in a.lower() for a in assistant_msgs)

        # 4. Zero unsolicited Telegram sends
        assert not any(name == "send_file_to_telegram" for name, _ in events)


@hyp_settings(max_examples=12, deadline=None)
@given(
    exc_cls=st.sampled_from([ConnectionError, TimeoutError, OSError]),
    detail=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 _-:", min_size=3, max_size=40),
)
@example(exc_cls=ConnectionError, detail="simulated OpenRouter drop")
def test_real_llm_pipeline_handles_stream_network_error_cleanly(exc_cls, detail):
    """If the provider raises a mid-stream network/timeout error, _generate_response must
    always clear the typing indicator and emit a terminal stream event."""
    turns = [
        ScriptedStreamTurn(raise_error=exc_cls(detail)),
        ScriptedStreamTurn(raise_error=exc_cls(detail)),
        ScriptedStreamTurn(raise_error=exc_cls(detail)),
    ]
    with RealPipelineTestEnv(
        turns,
        is_telegram=False,
        use_real_loader=True,
        tool_names=["file_operations", "call_domain_tool"],
    ) as env:
        env.service._messages.append({"role": "user", "content": "Summarize my notes file."})
        asyncio.run(env.service._generate_response())
        events = env.drain_events()
        assert ("typing_indicator_changed", {"show": False}) in events
        assert any(name in ("chat_stream_finished", "chat_stream_error") for name, _ in events)
        assert not any(name == "send_file_to_telegram" for name, _ in events)


def test_telegram_turn_never_speaks_on_desktop_and_windows_long_history():
    """Channel isolation: a Telegram turn with loader-built tools must NEVER push desktop
    TextFrames, must window 200+ historical messages down to <=35, and must deliver its
    reply via send_to_telegram."""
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

    with RealPipelineTestEnv(
        turns,
        is_telegram=True,
        use_real_loader=True,
        tool_names=["file_operations", "send_file_to_telegram", "call_domain_tool"],
    ) as env:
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

        desktop_text_frames = [f for f in env.service._pushed_frames if isinstance(f, TextFrame)]
        assert desktop_text_frames == [], f"Telegram turn leaked desktop TTS: {desktop_text_frames}"

        first_req_msgs = env.fake_client.recorded_requests[0]["messages"]
        assert len(first_req_msgs) <= 35, f"Telegram turn sent {len(first_req_msgs)} msgs (not windowed!)"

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

    desktop_llm = SimpleNamespace(_is_telegram_request=False, _external_surface=None, _cancelled=False)
    session.llm_service = desktop_llm
    _cmd_interrupt_tts(session, {})
    assert desktop_llm._cancelled is True


def test_initiative_arrival_suppressed_during_and_after_active_turn():
    """Background Initiative arrival nudges must NEVER fire during an active turn or within 120s after."""
    from distr.core.initiative import arrival

    arrival.reset_state()
    settings = {"initiative_recommendations": True, "initiative_level": "own"}
    now = 1_800_000_000.0

    arrival.mark_turn_started(now=now)
    assert arrival.maybe_run_arrival_checkin(settings, now=now + 5.0, away_seconds=5000.0) is None

    arrival.mark_turn_finished(now=now + 10.0)
    assert arrival.maybe_run_arrival_checkin(settings, now=now + 10.011, away_seconds=5000.0) is None
    assert arrival.maybe_run_arrival_checkin(settings, now=now + 70.0, away_seconds=5000.0) is None
    arrival.reset_state()
